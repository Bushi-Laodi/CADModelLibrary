"""Publish a verified historical snapshot into a new NTFS directory."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import logging
import os
from pathlib import Path, PureWindowsPath
from tempfile import mkdtemp
from time import sleep

from cad_library.config import VersionControlConfig
from cad_library.contracts import ExportResult, SnapshotFile, TaskContext, TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.hashing import check_cancelled, digest_stream
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import (
    check_sibling_names, directory_chain, local_path, relative_path, verify_child,
)
from cad_library.core.storage.version_control.workspace import ChunkCancellation
from cad_library.exceptions import VersionControlError

_LOG = logging.getLogger(__name__)
_RETRYABLE_DELETE_ERRORS = {5, 32, 33, 145}


def _log_cleanup_failure(action: str, exc: OSError | VersionControlError) -> None:
    _LOG.warning(
        "P6 export %s (%s, winerror=%s, errno=%s).",
        action, type(exc).__name__, getattr(exc, "winerror", None), getattr(exc, "errno", None),
    )


def _overlaps(left: PureWindowsPath, right: PureWindowsPath) -> bool:
    return all(windows.compare_names(a, b) == 0 for a, b in zip(left.parts, right.parts))


def _stored_location(root: Path) -> tuple[str, PureWindowsPath] | None:
    """Normalize whatever ancestors are still online without opening the bound root."""
    for ancestor in root.parents:
        try:
            with directory_chain(ancestor) as handle:
                volume, path = windows.final_volume_path(handle)
            return volume, path / root.relative_to(ancestor)
        except (OSError, VersionControlError):
            continue
    return None


def _check_boundary(
    target: Path, parent: int, data_root: Path, bound_roots: tuple[tuple[Path, str], ...],
) -> None:
    volume, canonical_parent = windows.final_volume_path(parent)
    canonical_target = canonical_parent / target.name
    with directory_chain(data_root) as handle:
        managed_volume, managed_path = windows.final_volume_path(handle)
    if volume == managed_volume and _overlaps(canonical_target, managed_path):
        raise VersionControlError("UNSAFE_PATH", "不能导出到版本库存储范围内。")

    bound_ids = {identity for _, identity in bound_roots}
    for ancestor in target.parents:
        with windows.hold_directory(ancestor) as handle:
            if windows.file_identity(handle) in bound_ids:
                raise VersionControlError("UNSAFE_PATH", "不能导出到已绑定的工程范围内。")
    for root, _ in bound_roots:
        if _overlaps(target, root):
            raise VersionControlError("UNSAFE_PATH", "不能导出到已绑定的工程范围内。")
        stored = _stored_location(root)
        if stored is not None and volume == stored[0] and _overlaps(canonical_target, stored[1]):
            raise VersionControlError("UNSAFE_PATH", "不能导出到已绑定的工程范围内。")


def _check_snapshot_paths(snapshot: tuple[SnapshotFile, ...], task: TaskContext) -> None:
    directories: dict[str, set[str]] = {}
    files: dict[str, list[str]] = {}
    for entry in snapshot:
        check_cancelled(task)
        parts = relative_path(entry.relative_path).split("/")
        for index, name in enumerate(parts[:-1]):
            directories.setdefault("/".join(parts[:index]), set()).add(name)
        files.setdefault("/".join(parts[:-1]), []).append(parts[-1])
    for parent in directories.keys() | files.keys():
        check_cancelled(task)
        check_sibling_names([*directories.get(parent, ()), *files.get(parent, ())])


def _check_target_absent(target: Path) -> None:
    # lstat also recognizes NTFS short aliases without following a target link.
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        raise VersionControlError("EXPORT_CONFLICT", "导出目标已存在，请选择新的目录名称。")
    # Also reject equivalent siblings in case-sensitive NTFS directories.
    with os.scandir(target.parent) as entries:
        for entry in entries:
            if windows.compare_names(entry.name, target.name) == 0:
                raise VersionControlError("EXPORT_CONFLICT", "导出目标已存在，请选择新的目录名称。")


class _Staging:
    def __init__(self, path: Path, handle: int) -> None:
        self.path = path
        self.handle = handle
        self.directories = {path: windows.file_identity(handle)}
        self.files: dict[Path, tuple[str, SnapshotFile]] = {}

    @contextmanager
    def directory(self, path: Path, *, create: bool = False) -> Iterator[int]:
        """Check every nested directory against the identity saved at creation."""
        parts = path.relative_to(self.path).parts
        with ExitStack() as held:
            current, handle = self.path, self.handle
            for part in parts:
                current = current / part
                new = current not in self.directories and create
                if new:
                    try:
                        current.mkdir()
                    except FileExistsError as exc:
                        raise VersionControlError("UNSAFE_PATH", "导出目录名称发生冲突。") from exc
                child = held.enter_context(windows.hold_directory(current))
                verify_child(handle, child, part)
                identity = windows.file_identity(child)
                if new:
                    self.directories[current] = identity
                elif self.directories.get(current) != identity:
                    raise VersionControlError("UNSAFE_PATH", "导出暂存目录已被替换。")
                handle = child
            yield handle

    def copy(self, store: ObjectStore, repo_id: str, entry: SnapshotFile, task: TaskContext) -> None:
        output = self.path / entry.relative_path
        with self.directory(output.parent, create=True) as parent:
            with store.open_verified(repo_id, entry.sha256, task, size_bytes=entry.size_bytes) as source:
                try:
                    destination = output.open("xb")
                except FileExistsError as exc:
                    raise VersionControlError("UNSAFE_PATH", "导出文件名称发生冲突。") from exc
                with destination:
                    handle = windows.stream_handle(destination)
                    verify_child(parent, handle, output.name)
                    self.files[output] = (windows.file_identity(handle), entry)
                    digest_stream(source, task, output=destination)

    def relocate(self, destination: Path) -> None:
        """Rebase tracked entries after renaming the very same directory handle."""
        self.directories = {
            destination / path.relative_to(self.path): identity for path, identity in self.directories.items()
        }
        self.files = {
            destination / path.relative_to(self.path): record for path, record in self.files.items()
        }
        self.path = destination

    def verify(self, task: TaskContext | None) -> None:
        """Check the complete staging tree and reread its actual output bytes."""
        expected: dict[Path, set[str]] = {directory: set() for directory in self.directories}
        for path in (*self.directories, *self.files):
            if path != self.path:
                expected[path.parent].add(path.name)
        chunks = None if task is None else ChunkCancellation(task)
        for directory, expected_names in expected.items():
            check_cancelled(task)
            with self.directory(directory) as handle, os.scandir(directory) as entries:
                if {entry.name for entry in entries} != expected_names:
                    raise VersionControlError("UNSAFE_PATH", "导出暂存中出现了未预期的条目。")
                for name in expected_names:
                    path = directory / name
                    if path in self.files:
                        identity, entry = self.files[path]
                        check_cancelled(task)
                        with windows.open_reader(path) as stream:
                            child = windows.stream_handle(stream)
                            verify_child(handle, child, name)
                            if windows.file_identity(child) != identity or os.fstat(stream.fileno()).st_nlink != 1:
                                raise VersionControlError("UNSAFE_PATH", "导出暂存文件已被替换。")
                            if digest_stream(stream, chunks) != (entry.sha256, entry.size_bytes):
                                raise VersionControlError("STORAGE_ERROR", "导出暂存文件校验失败。")

    def cleanup_entries(self) -> None:
        """Delete only recorded descendants, releasing child handles before deleting their parents."""
        for path, (identity, _) in self.files.items():
            try:
                with self.directory(path.parent) as parent, windows.open_reader(path, delete=True) as stream:
                    handle = windows.stream_handle(stream)
                    verify_child(parent, handle, path.name)
                    if windows.file_identity(handle) == identity and os.fstat(stream.fileno()).st_nlink == 1:
                        windows.delete_on_close(handle)
            except (OSError, VersionControlError) as exc:
                _log_cleanup_failure("could not remove a staging file", exc)
        for path, identity in reversed(self.directories.items()):
            if path == self.path:
                continue
            try:
                with self.directory(path.parent) as parent, windows.hold_directory(path, delete=True) as handle:
                    verify_child(parent, handle, path.name)
                    if windows.file_identity(handle) == identity:
                        windows.delete_on_close(handle)
            except (OSError, VersionControlError) as exc:
                _log_cleanup_failure("could not remove a staging subdirectory", exc)

    def cleanup_root(self, parent: int) -> None:
        """Retry a transient root deletion only after the operation's handles have closed."""
        for delay in (0.01, 0.03, None):
            try:
                with windows.hold_directory(self.path, delete=True) as handle:
                    verify_child(parent, handle, self.path.name)
                    if windows.file_identity(handle) != self.directories[self.path]:
                        return
                    windows.delete_on_close(handle)
                self.path.lstat()
            except FileNotFoundError:
                return
            except (OSError, VersionControlError) as exc:
                _log_cleanup_failure("could not remove the staging root", exc)
                if getattr(exc, "winerror", None) not in _RETRYABLE_DELETE_ERRORS:
                    return
            else:
                _LOG.warning("P6 export staging root still exists after the delete handle closed.")
            if delay is not None:
                sleep(delay)


def _publish(staging: _Staging, target: Path) -> None:
    source = staging.path
    try:
        windows.rename_no_replace(staging.handle, target)
    except FileExistsError as exc:
        raise VersionControlError("EXPORT_CONFLICT", "导出目标已被占用。") from exc
    except OSError:
        _check_target_absent(target)
        raise
    staging.relocate(target)
    try:
        # NTFS may refuse a directory rename while descendants are open. Verify
        # the tree now bound to the published name before reporting success.
        staging.verify(None)
    except (OSError, VersionControlError) as verification_error:
        try:
            windows.rename_no_replace(staging.handle, source)
            staging.relocate(source)
        except OSError as exc:
            _log_cleanup_failure("could not roll back the renamed staging root", exc)
            code = verification_error.code if isinstance(verification_error, VersionControlError) else "STORAGE_ERROR"
            raise VersionControlError(
                code, "导出失败，目标目录可能残留未通过校验的文件，请勿使用",
            ) from exc
        raise


def export_snapshot(
    config: VersionControlConfig, repo_id: str, snapshot: tuple[SnapshotFile, ...],
    bound_roots: tuple[tuple[Path, str], ...], target: Path, task: TaskContext,
) -> ExportResult:
    if not isinstance(target, Path) or not target.is_absolute() or not target.name:
        raise VersionControlError("INVALID_ARGUMENT", "请选择已有上级目录并输入新的导出目录名称。")
    local_path(target)
    check_cancelled(task)
    _check_snapshot_paths(snapshot, task)
    try:
        with ExitStack() as held:
            try:
                parent = held.enter_context(directory_chain(target.parent))
            except FileNotFoundError as exc:
                raise VersionControlError("INVALID_ARGUMENT", "导出上级目录不存在。") from exc
            _check_boundary(target, parent, config.data_root, bound_roots)
            _check_target_absent(target)
            check_cancelled(task)
            path = Path(mkdtemp(prefix=".p6-export-", dir=target.parent))
            staging: _Staging | None = None
            try:
                with windows.hold_directory(path, delete=True) as handle:
                    verify_child(parent, handle, path.name)
                    staging = _Staging(path, handle)
                    try:
                        store = ObjectStore(config)
                        chunks = ChunkCancellation(task)
                        total = len(snapshot)
                        task.report_progress(TaskProgress("导出历史文件", 0, total, "files"))
                        for index, entry in enumerate(snapshot, 1):
                            check_cancelled(task)
                            staging.copy(store, repo_id, entry, chunks)
                            task.report_progress(TaskProgress("导出历史文件", index, total, "files"))
                        task.report_progress(TaskProgress("校验导出文件", 0, None, "files"))
                        _check_target_absent(target)
                        task.report_progress(TaskProgress("发布导出目录", 0, None, "files"))
                        staging.verify(task)
                        check_cancelled(task)
                        _publish(staging, target)
                    finally:
                        if staging.path == path:
                            staging.cleanup_entries()
            finally:
                if staging is not None and staging.path == path:
                    staging.cleanup_root(parent)
    except OSError as exc:
        raise VersionControlError("STORAGE_ERROR", "无法写入或发布导出目录。") from exc
    return ExportResult(target, len(snapshot), sum(file.size_bytes for file in snapshot))
