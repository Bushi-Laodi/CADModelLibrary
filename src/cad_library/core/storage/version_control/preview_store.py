"""Own historical preview copies without giving callers authority over paths."""

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
from threading import Lock
from uuid import uuid4

from cad_library.config import VersionControlConfig
from cad_library.contracts import PreviewSource, SnapshotFile, TaskContext, TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.hashing import check_cancelled, digest_stream
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import directory_chain, verify_child
from cad_library.core.storage.version_control.workspace import ChunkCancellation
from cad_library.exceptions import VersionControlError

_LOG = logging.getLogger(__name__)
_ID = re.compile(r"[a-f0-9]{32}")
_SUFFIXES = {".step", ".stp", ".stl"}
_MARKER = ".preview-owner"


@dataclass
class _Copy:
    directory_id: str
    filename: str
    file_id: str | None = None
    marker_id: str | None = None

    def marker(self) -> bytes:
        return f"p6-preview-v1\n{self.directory_id}\n{self.filename}\n{self.file_id}\n".encode("ascii")


class PreviewStore:
    def __init__(self, config: VersionControlConfig) -> None:
        self._root = config.data_root / "previews"
        self._store = ObjectStore(config)
        self._copies: dict[str, _Copy] = {}
        self._lock = Lock()

    def prepare(
        self, repo_id: str, commit_id: str, entry: SnapshotFile, task: TaskContext,
    ) -> PreviewSource:
        suffix = Path(entry.relative_path).suffix
        if suffix.lower() not in _SUFFIXES:
            raise VersionControlError("PREVIEW_UNSUPPORTED", "该文件格式不支持历史预览。")
        token = uuid4().hex
        directory = self._root / token
        info: _Copy | None = None
        chunks = ChunkCancellation(task)
        task.report_progress(TaskProgress("准备历史预览", 0, 1, "files"))
        try:
            with self._store.open_verified(repo_id, entry.sha256, chunks, size_bytes=entry.size_bytes) as source:
                with directory_chain(self._root) as parent:
                    check_cancelled(task)
                    directory.mkdir()
                    with windows.hold_directory(directory) as handle:
                        verify_child(parent, handle, token)
                        info = _Copy(windows.file_identity(handle), "model" + suffix)
                        local_path = directory / info.filename
                        with local_path.open("xb") as output:
                            child = windows.stream_handle(output)
                            verify_child(handle, child, info.filename)
                            info.file_id = windows.file_identity(child)
                            with (directory / _MARKER).open("xb") as marker:
                                child = windows.stream_handle(marker)
                                verify_child(handle, child, _MARKER)
                                info.marker_id = windows.file_identity(child)
                                marker.write(info.marker())
                                marker.flush()
                                os.fsync(marker.fileno())
                            if digest_stream(source, chunks, output=output) != (entry.sha256, entry.size_bytes):
                                raise VersionControlError("REPOSITORY_CORRUPT", "历史对象的大小或内容不符。")
            task.report_progress(TaskProgress("准备历史预览", 1, 1, "files"))
            check_cancelled(task)
        except BaseException as exc:
            if info is not None:
                # Track a copy whose immediate cleanup fails so shutdown can retry.
                with self._lock:
                    self._copies[token] = info
                self._try_release(token)
            if isinstance(exc, OSError):
                raise VersionControlError("STORAGE_ERROR", "无法写入历史预览临时文件。") from exc
            raise
        assert info is not None
        with self._lock:
            self._copies[token] = info
        return PreviewSource(token, repo_id, commit_id, entry.relative_path, local_path)

    def release(self, token: str) -> None:
        if not isinstance(token, str) or not _ID.fullmatch(token):
            raise VersionControlError("INVALID_ARGUMENT", "预览标识无效。")
        with self._lock:
            copy = self._copies.get(token)
            if copy is not None:
                try:
                    self._remove(token, copy)
                except OSError as exc:
                    raise VersionControlError("STORAGE_ERROR", "无法释放历史预览临时文件。") from exc
                del self._copies[token]

    def _try_release(self, token: str) -> None:
        try:
            self.release(token)
        except VersionControlError as exc:
            _LOG.warning("P6 preview cleanup deferred (%s).", exc.code)

    def close(self) -> None:
        """Called under the database instance lock after GUI workers have drained."""
        with self._lock:
            tokens = tuple(self._copies)
        for token in tokens:
            self._try_release(token)

    def recover(self) -> None:
        """Reclaim abandoned, identity-matched copies while the instance lock is held."""
        try:
            with directory_chain(self._root), os.scandir(self._root) as entries:
                tokens = tuple(entry.name for entry in entries if _ID.fullmatch(entry.name))
        except (OSError, VersionControlError):
            _LOG.warning("P6 could not inspect abandoned previews.")
            return
        for token in tokens:
            try:
                info = self._read_marker(token)
                if info is not None:
                    self._remove(token, info)
            except (OSError, VersionControlError):
                _LOG.warning("P6 retained an unavailable or unrecognized preview copy.")

    def _read_marker(self, token: str) -> _Copy | None:
        directory = self._root / token
        try:
            with directory_chain(directory) as parent, windows.open_reader(directory / _MARKER) as marker:
                handle = windows.stream_handle(marker)
                verify_child(parent, handle, _MARKER)
                if os.fstat(marker.fileno()).st_nlink != 1:
                    return None
                try:
                    version, directory_id, filename, file_id = marker.read(512).decode("ascii").splitlines()
                except ValueError:
                    return None
                if (
                    version != "p6-preview-v1" or directory_id != windows.file_identity(parent)
                    or not filename.startswith("model") or filename[5:].lower() not in _SUFFIXES
                    or not re.fullmatch(r"volume\{[a-f0-9-]+\}:[a-f0-9]{32}", file_id)
                ):
                    return None
                return _Copy(directory_id, filename, file_id, windows.file_identity(handle))
        except FileNotFoundError:
            return None

    def _remove(self, token: str, info: _Copy) -> None:
        directory = self._root / token
        with directory_chain(self._root) as parent:
            try:
                with windows.hold_directory(directory, delete=True) as handle:
                    verify_child(parent, handle, token)
                    if windows.file_identity(handle) != info.directory_id:
                        raise VersionControlError("UNSAFE_PATH", "预览暂存目录已被替换。")
                    with os.scandir(directory) as entries:
                        names = {entry.name for entry in entries}
                    owned = {
                        name for name, identity in ((info.filename, info.file_id), (_MARKER, info.marker_id))
                        if identity is not None
                    }
                    if not names.issubset(owned):
                        raise VersionControlError("UNSAFE_PATH", "预览暂存包含归属不明的内容。")
                    for name, identity in ((info.filename, info.file_id), (_MARKER, info.marker_id)):
                        if identity is None:
                            continue
                        try:
                            with windows.open_reader(directory / name, delete=True) as file:
                                child = windows.stream_handle(file)
                                verify_child(handle, child, name)
                                if windows.file_identity(child) != identity or os.fstat(file.fileno()).st_nlink != 1:
                                    raise VersionControlError("UNSAFE_PATH", "预览暂存文件已被替换。")
                                windows.delete_on_close(child)
                        except FileNotFoundError:
                            continue
                    windows.delete_on_close(handle)
            except FileNotFoundError:
                return
            try:
                directory.lstat()
            except FileNotFoundError:
                return
            raise VersionControlError("STORAGE_ERROR", "历史预览暂存目录尚未释放。")
