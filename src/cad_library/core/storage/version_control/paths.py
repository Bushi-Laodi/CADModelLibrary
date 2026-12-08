"""Validate Windows paths and hold directory chains during storage operations."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, ExitStack
from functools import cmp_to_key
from pathlib import Path
import re
import stat

from cad_library.core.storage.version_control import windows
from cad_library.exceptions import VersionControlError

_DRIVE = re.compile(r"[A-Za-z]:")
_REPO_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)
_INVALID = re.compile(r'[<>:"\\|?*\x00-\x1f]')
DATA_DIRECTORIES = ("repositories", "staging", "previews", "locks")


def _validate_component(name: str) -> None:
    if (
        not name or name in (".", "..") or name.endswith((" ", "."))
        or _INVALID.search(name) or _DEVICE.fullmatch(name.split(".")[0].rstrip(" "))
    ):
        raise VersionControlError("UNSAFE_PATH", "The path contains a disallowed name.")


def relative_path(value: str) -> str:
    """Validate a POSIX relative path, preserving the actual spelling."""
    for name in value.split("/"):
        _validate_component(name)
    return value


def local_path(path: Path) -> Path:
    """Reject non-drive paths and unsafe components before filesystem access."""
    if not path.is_absolute() or not _DRIVE.fullmatch(path.drive):
        raise VersionControlError("UNSAFE_PATH", "An absolute local drive path is required.")
    for part in path.parts[1:]:
        _validate_component(part)
    return path


def object_relative_path(repo_id: str, sha256: str) -> str:
    if not _REPO_ID.fullmatch(repo_id):
        raise VersionControlError("INVALID_ARGUMENT", "Invalid repository identifier.")
    _validate_component(repo_id)
    if not _SHA256.fullmatch(sha256):
        raise VersionControlError("INVALID_ARGUMENT", "Invalid SHA-256 digest.")
    return f"repositories/{repo_id}/objects/{sha256[:2]}/{sha256}"


def check_sibling_names(names: Iterable[str]) -> None:
    entries = list(names)
    for name in entries:
        _validate_component(name)
    entries.sort(key=cmp_to_key(windows.compare_names))
    for left, right in zip(entries, entries[1:]):
        if windows.compare_names(left, right) == 0:
            raise VersionControlError("UNSAFE_PATH", "目录中存在 Windows 等价名称冲突。")


def verify_child(parent: int, child: int, name: str | None = None) -> None:
    """Verify direct parentage using open handles and normalized volume paths."""
    parent_volume, parent_path = windows.final_volume_path(parent)
    child_volume, child_path = windows.final_volume_path(child)
    if (
        parent_volume != child_volume or child_path.parent.parts != parent_path.parts
        or (name is not None and child_path.name != name)
    ):
        raise VersionControlError("UNSAFE_PATH", "条目不属于预期的目录。")


@contextmanager
def directory_chain(path: Path, *, create: bool = False, delete_leaf: bool = False) -> Iterator[int]:
    """Open each directory without following a reparse point or sharing delete."""
    local_path(path)
    windows.require_ntfs(path.anchor)
    with ExitStack() as held:
        previous: int | None = None
        for directory in (*reversed(path.parents), path):
            delete = delete_leaf and directory == path
            try:
                handle = held.enter_context(windows.hold_directory(directory, delete=delete))
            except FileNotFoundError:
                if not create:
                    raise
                directory.mkdir(exist_ok=True)
                handle = held.enter_context(windows.hold_directory(directory, delete=delete))
            if previous is None:
                _, physical = windows.final_volume_path(handle)
                if physical.parts:
                    raise VersionControlError("UNSAFE_PATH", "A physical volume root is required.")
            else:
                verify_child(previous, handle)
            previous = handle
        yield handle


def regular_file(path: Path, *, missing_ok: bool = False) -> bool:
    """Check a managed leaf after its parent directory chain is held."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return False
        raise
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or metadata.st_nlink != 1
    ):
        raise VersionControlError("UNSAFE_PATH", "The managed file is not a plain file.")
    return True


def initialize_layout(root: Path) -> None:
    try:
        with directory_chain(root, create=True):
            for name in DATA_DIRECTORIES:
                with directory_chain(root / name, create=True):
                    pass
    except OSError as exc:
        raise VersionControlError("STORAGE_ERROR", "Could not initialize P6 storage.") from exc


def require_separate_workspace(workspace: Path, data_root: Path) -> None:
    """Reject overlap in either direction, including Windows path aliases."""
    try:
        with directory_chain(workspace) as source_handle, directory_chain(data_root) as root_handle:
            source_volume, source = windows.final_volume_path(source_handle)
            root_volume, managed = windows.final_volume_path(root_handle)
            if source_volume == root_volume and (
                source.is_relative_to(managed) or managed.is_relative_to(source)
            ):
                raise VersionControlError("UNSAFE_PATH", "Workspace overlaps P6 storage.")
    except OSError as exc:
        raise VersionControlError("STORAGE_ERROR", "Could not inspect the directory boundary.") from exc
