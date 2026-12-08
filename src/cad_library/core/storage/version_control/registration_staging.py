"""Registration-owned staging that survives an interrupted operation."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import BinaryIO
from uuid import uuid4

from cad_library.contracts import TaskContext
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.hashing import digest_stream
from cad_library.core.storage.version_control.paths import directory_chain, verify_child
from cad_library.exceptions import VersionControlError

_OPERATION_ID = re.compile(r"[a-f0-9]{32}")
_PAYLOAD = re.compile(r"[a-f0-9]{32}\.payload")
_OWNER = ".registration-owner"


@dataclass(frozen=True)
class StagedObject:
    path: Path
    sha256: str
    size_bytes: int
    file_id: str


class RegistrationStaging:
    def __init__(self, root: Path) -> None:
        self.directory = root / "staging" / "registrations"

    def path_for(self, operation_id: str) -> Path:
        if not _OPERATION_ID.fullmatch(operation_id):
            raise VersionControlError("UNSAFE_PATH", "注册操作标识无效。")
        return self.directory / operation_id

    def validate_payload(self, path: Path) -> str:
        operation_id = path.parent.name
        if path.parent != self.path_for(operation_id) or not _PAYLOAD.fullmatch(path.name):
            raise VersionControlError("UNSAFE_PATH", "对象不在注册暂存目录。")
        return operation_id

    def operation_ids(self) -> tuple[str, ...]:
        try:
            with directory_chain(self.directory), os.scandir(self.directory) as entries:
                return tuple(sorted(entry.name for entry in entries if _OPERATION_ID.fullmatch(entry.name)))
        except FileNotFoundError:
            return ()

    @staticmethod
    def _owner_bytes(operation_id: str, handle: int) -> bytes:
        return f"p6-register-v1\n{operation_id}\n{windows.file_identity(handle)}\n".encode("ascii")

    def create(self, operation_id: str) -> None:
        path = self.path_for(operation_id)
        try:
            with directory_chain(self.directory, create=True):
                path.mkdir()
                with directory_chain(path) as handle, (path / _OWNER).open("xb") as owner:
                    owner.write(self._owner_bytes(operation_id, handle))
                    owner.flush()
                    os.fsync(owner.fileno())
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法创建注册暂存目录。") from exc

    @contextmanager
    def hold_operation(self, operation_id: str, *, delete: bool = False) -> Iterator[tuple[Path, int]]:
        path = self.path_for(operation_id)
        with directory_chain(path, delete_leaf=delete) as handle:
            expected = self._owner_bytes(operation_id, handle)
            try:
                with windows.open_reader(path / _OWNER) as owner:
                    verify_child(handle, windows.stream_handle(owner), _OWNER)
                    matches = owner.read(len(expected) + 1) == expected
            except FileNotFoundError:
                matches = False
            if not matches:
                raise VersionControlError("STORAGE_ERROR", "无法确认注册暂存归属。")
            yield path, handle

    def stage(self, operation_id: str, source: BinaryIO, task: TaskContext) -> StagedObject:
        """Copy protected source bytes, hash them and persist the staged object."""
        try:
            with self.hold_operation(operation_id) as (path, directory):
                staged = path / f"{uuid4().hex}.payload"
                with staged.open("xb") as output:
                    handle = windows.stream_handle(output)
                    verify_child(directory, handle, staged.name)
                    digest, size = digest_stream(source, task, output=output, source_error="SCAN_INCOMPLETE")
                    output.flush()
                    os.fsync(output.fileno())
                    file_id = windows.file_identity(handle)
                return StagedObject(staged, digest, size, file_id)
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法写入注册暂存。") from exc

    def cleanup(self, operation_id: str) -> None:
        """Remove only verified private payloads, leaving unknown entries intact."""
        try:
            with self.hold_operation(operation_id, delete=True) as (path, directory):
                with os.scandir(path) as entries:
                    names = [entry.name for entry in entries if entry.name != _OWNER]
                if any(not _PAYLOAD.fullmatch(name) for name in names):
                    raise VersionControlError("STORAGE_ERROR", "注册暂存含归属不明的文件。")
                for name in [*names, _OWNER]:
                    with windows.open_reader(path / name, delete=True) as file:
                        handle = windows.stream_handle(file)
                        verify_child(directory, handle, name)
                        if os.fstat(file.fileno()).st_nlink != 1:
                            raise VersionControlError("UNSAFE_PATH", "注册暂存包含硬链接。")
                        windows.delete_on_close(handle)
                windows.delete_on_close(directory)
        except FileNotFoundError:
            if not self.path_for(operation_id).exists():
                return
            raise VersionControlError("STORAGE_ERROR", "清理期间暂存内容发生变化。") from None
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法清理注册暂存目录。") from exc
