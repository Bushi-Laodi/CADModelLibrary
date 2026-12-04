"""Windows handles used to enforce local NTFS access and sharing rules."""

from collections.abc import Iterator
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as w
import os
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO

from cad_library.exceptions import VersionControlError

if os.name == "nt":
    import msvcrt

    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _api(name: str, result: type, *args: type) -> Any:
        function = getattr(_kernel, name)
        function.restype = result
        function.argtypes = args
        return function

    _create = _api("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                   w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    _close = _api("CloseHandle", w.BOOL, w.HANDLE)
    _info = _api("GetFileInformationByHandleEx", w.BOOL, w.HANDLE, ct.c_int,
                 w.LPVOID, w.DWORD)
    _drive_type = _api("GetDriveTypeW", w.UINT, w.LPCWSTR)
    _volume = _api("GetVolumeInformationW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.DWORD,
                   w.LPVOID, w.LPVOID, w.LPVOID, w.LPWSTR, w.DWORD)
    _lock = _api("LockFileEx", w.BOOL, w.HANDLE, w.DWORD, w.DWORD,
                 w.DWORD, w.DWORD, w.LPVOID)
    _final_path = _api("GetFinalPathNameByHandleW", w.DWORD, w.HANDLE, w.LPWSTR,
                      w.DWORD, w.DWORD)


class _Overlapped(ct.Structure):
    _fields_ = [
        ("internal", ct.c_size_t), ("internal_high", ct.c_size_t),
        ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE),
    ]


def require_ntfs(anchor: str) -> None:
    if os.name != "nt" or _drive_type(anchor) not in (2, 3):
        raise VersionControlError("UNSAFE_PATH", "A local NTFS volume is required.")
    filesystem = ct.create_unicode_buffer(32)
    if not _volume(anchor, None, 0, None, None, None, filesystem, len(filesystem)):
        raise ct.WinError(ct.get_last_error())
    if filesystem.value != "NTFS":
        raise VersionControlError("UNSAFE_PATH", "A local NTFS volume is required.")


def _open(path: Path, *, directory: bool, lock_file: bool = False) -> int:
    read_data, write_data = 0x80000000, 0x40000000
    access = 0 if directory else read_data | (write_data if lock_file else 0)
    share = 3 if directory or lock_file else 1  # never share DELETE
    # OPEN_REPARSE_POINT prevents following the final component.
    flags = 0x00200000 | 0x02000000
    handle = _create(str(path), access, share, None, 4 if lock_file else 3, flags, None)
    if handle == ct.c_void_p(-1).value:
        error = ct.get_last_error()
        if error in (2, 3):
            raise FileNotFoundError("Path does not exist.")
        raise ct.WinError(error)
    try:
        attributes = (w.DWORD * 2)()
        if not _info(handle, 9, ct.byref(attributes), ct.sizeof(attributes)):
            raise ct.WinError(ct.get_last_error())
        if attributes[0] & 0x400 or bool(attributes[0] & 0x10) != directory:
            raise VersionControlError("UNSAFE_PATH", "Unexpected file type or reparse point.")
        return handle
    except BaseException:
        _close(handle)
        raise


@contextmanager
def hold_directory(path: Path) -> Iterator[int]:
    handle = _open(path, directory=True)
    try:
        yield handle
    finally:
        _close(handle)


def final_volume_path(handle: int) -> tuple[str, PureWindowsPath]:
    """Get the canonical NTFS volume GUID path from an open handle."""
    buffer = ct.create_unicode_buffer(512)
    while True:
        length = _final_path(handle, buffer, len(buffer), 1)  # VOLUME_NAME_GUID
        if not length:
            raise ct.WinError(ct.get_last_error())
        if length < len(buffer):
            # Python 3.11 pathlib does not parse a volume GUID as a drive.
            volume, _, relative = buffer.value[4:].partition("\\")
            if not buffer.value.startswith("\\\\?\\Volume{") or not volume.endswith("}"):
                raise VersionControlError("UNSAFE_PATH", "Could not identify the local volume.")
            return volume.casefold(), PureWindowsPath(relative)
        buffer = ct.create_unicode_buffer(length)


@contextmanager
def open_reader(path: Path) -> Iterator[BinaryIO]:
    handle = _open(path, directory=False)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


@contextmanager
def instance_lock(path: Path) -> Iterator[None]:
    handle = _open(path, directory=False, lock_file=True)
    try:
        if not _lock(handle, 3, 0, 1, 0, ct.byref(_Overlapped())):
            error = ct.get_last_error()
            if error == 33:
                raise VersionControlError("REPOSITORY_BUSY", "The P6 data root is in use.")
            raise ct.WinError(error)
        yield
    finally:
        _close(handle)
