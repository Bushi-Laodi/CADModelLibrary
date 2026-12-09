"""Protected workspace traversal shared by registration and ordinary scans."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import BinaryIO

from cad_library.contracts import SnapshotFile, TaskContext, TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.hashing import check_cancelled, digest_stream
from cad_library.core.storage.version_control.paths import (
    check_sibling_names, directory_chain, local_path, verify_child,
)
from cad_library.exceptions import VersionControlError


@contextmanager
def hold_root(path: Path, expected: str | None = None) -> Iterator[tuple[int, str]]:
    """Hold a readable root under its verified ancestors."""
    local_path(path)
    with ExitStack() as stack:
        try:
            handle = stack.enter_context(directory_chain(path))
            identity = windows.file_identity(handle)
            with os.scandir(path):
                pass
        except OSError as exc:
            raise VersionControlError("ROOT_UNAVAILABLE", "无法访问工程根目录。") from exc
        if expected is not None and identity != expected:
            raise VersionControlError("ROOT_UNAVAILABLE", "工程根目录身份已变化。")
        yield handle, identity


@dataclass(frozen=True)
class _FileState:
    identity: str
    size: int
    mtime_ns: int


def _state(stream: BinaryIO) -> _FileState:
    status = os.fstat(stream.fileno())
    return _FileState(windows.file_identity(windows.stream_handle(stream)), status.st_size, status.st_mtime_ns)


class ChunkCancellation:
    """Keep chunk cancellation while the caller reports task-level file progress."""

    def __init__(self, task: TaskContext) -> None:
        self._task = task

    def is_cancelled(self) -> bool:
        return self._task.is_cancelled()

    def report_progress(self, progress: TaskProgress) -> None:
        return None


@dataclass(frozen=True)
class _Manifest:
    directories: dict[str, str]
    files: dict[str, _FileState]


def _enumerate(root: Path, root_handle: int, extensions: frozenset[str], task: TaskContext) -> _Manifest:
    manifest = _Manifest({}, {})

    def visit(directory: Path, handle: int, prefix: str) -> None:
        check_cancelled(task)
        manifest.directories[prefix] = windows.file_identity(handle)
        with os.scandir(directory) as entries:
            names: list[str] = []
            for entry in entries:
                check_cancelled(task)
                names.append(entry.name)
        check_sibling_names(names)
        for name in names:
            check_cancelled(task)
            path = directory / name
            relative = prefix + name
            metadata = path.lstat()
            if metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise VersionControlError("UNSAFE_PATH", "工程目录包含不支持的重解析点。")
            if stat.S_ISDIR(metadata.st_mode):
                with windows.hold_directory(path) as child:
                    verify_child(handle, child, name)
                    visit(path, child, relative + "/")
            elif path.suffix.lower() in extensions:
                with windows.open_reader(path) as stream:
                    verify_child(handle, windows.stream_handle(stream), name)
                    state = _state(stream)
                    if (
                        (state.size, state.mtime_ns) != (metadata.st_size, metadata.st_mtime_ns)
                        or os.fstat(stream.fileno()).st_ino != metadata.st_ino
                    ):
                        raise VersionControlError("SCAN_INCOMPLETE", "枚举时文件发生变化。")
                    manifest.files[relative] = state

    visit(root, root_handle, "")
    return manifest


def read_workspace(
    root: Path, root_handle: int, extensions: frozenset[str], task: TaskContext, *,
    read_file: Callable[[str, BinaryIO, TaskContext], tuple[str, int]] | None = None,
) -> tuple[SnapshotFile, ...]:
    """Read only complete scans and recheck all traversed directory and tracked file identities."""
    try:
        check_cancelled(task)
        task.report_progress(TaskProgress("枚举工程文件", 0, None, "files"))
        before = _enumerate(root, root_handle, extensions, task)
        total = len(before.files)
        task.report_progress(TaskProgress("读取工程文件", 0, total, "files"))
        result: list[SnapshotFile] = []
        chunks = ChunkCancellation(task)
        for index, relative in enumerate(sorted(before.files), 1):
            check_cancelled(task)
            path = root / relative
            prefix = relative.rpartition("/")[0]
            with directory_chain(path.parent) as parent, windows.open_reader(path) as stream:
                verify_child(parent, windows.stream_handle(stream), path.name)
                if (
                    windows.file_identity(parent) != before.directories[prefix + "/" if prefix else ""]
                    or _state(stream) != before.files[relative]
                ):
                    raise VersionControlError("SCAN_INCOMPLETE", "工程文件或目录已被替换。")
                if read_file is None:
                    digest, size = digest_stream(stream, chunks, source_error="SCAN_INCOMPLETE")
                else:
                    digest, size = read_file(relative, stream, chunks)
                if _state(stream) != before.files[relative] or size != before.files[relative].size:
                    raise VersionControlError("SCAN_INCOMPLETE", "读取期间工程文件发生变化。")
            result.append(SnapshotFile(relative, digest, size))
            task.report_progress(TaskProgress("读取工程文件", index, total, "files"))
        task.report_progress(TaskProgress("复验工程清单", 0, None, "files"))
        if _enumerate(root, root_handle, extensions, task) != before:
            raise VersionControlError("SCAN_INCOMPLETE", "工程清单已变化，请重新扫描。")
        check_cancelled(task)
        return tuple(result)
    except OSError as exc:
        raise VersionControlError("SCAN_INCOMPLETE", "无法完整读取工程工作区。") from exc
