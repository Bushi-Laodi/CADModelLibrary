"""Immutable, repository-local objects containing complete original bytes."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from cad_library.config import VersionControlConfig
from cad_library.contracts import TaskContext
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.hashing import check_cancelled, digest_stream
from cad_library.core.storage.version_control.paths import (
    directory_chain, local_path, object_relative_path, regular_file, verify_child,
)
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging, StagedObject
from cad_library.exceptions import VersionControlError


class ObjectStore:
    def __init__(self, config: VersionControlConfig) -> None:
        self._root = config.data_root

    def _path(self, repo_id: str, sha256: str) -> Path:
        return self._root / object_relative_path(repo_id, sha256)

    def exists(self, repo_id: str, sha256: str) -> bool:
        """Check the object type and presence without hashing its contents."""
        path = self._path(repo_id, sha256)
        try:
            with directory_chain(path.parent):
                return regular_file(path, missing_ok=True)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "Could not inspect the object.") from exc

    @contextmanager
    def open_verified(
        self, repo_id: str, sha256: str, task: TaskContext | None = None, *,
        size_bytes: int | None = None,
    ) -> Iterator[BinaryIO]:
        """Verify the digest and rewind the same protected handle for the reader."""
        path = self._path(repo_id, sha256)
        try:
            with directory_chain(path.parent) as parent, windows.open_reader(path) as source:
                self._verify_managed_file(parent, source, path.name)
                digest, size = digest_stream(source, task, phase="verify_object")
                if digest != sha256 or (size_bytes is not None and size != size_bytes):
                    raise VersionControlError("REPOSITORY_CORRUPT", "Object contents do not match.")
                source.seek(0)
                yield source
        except FileNotFoundError as exc:
            raise VersionControlError("REPOSITORY_CORRUPT", "The object is missing.") from exc
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "Could not access the object.") from exc

    def put_file(
        self, repo_id: str, source: Path, task: TaskContext | None = None,
    ) -> tuple[str, int]:
        """Stage and publish one object. This operation does not write SQLite."""
        self._path(repo_id, "0" * 64)  # Validate before creating temporary data.
        local_path(source)
        check_cancelled(task)
        staging = self._root / "staging"
        try:
            with directory_chain(staging, create=True), TemporaryDirectory(dir=staging) as work:
                work_path = Path(work)
                staged = work_path / "payload"
                with directory_chain(work_path) as stage_dir:
                    with (
                        directory_chain(source.parent),
                        windows.open_reader(source) as incoming,
                        staged.open("xb") as output,
                    ):
                        digest, size = digest_stream(incoming, task, output=output, phase="stage_object")
                        output.flush()
                        os.fsync(output.fileno())
                    self._publish(staged, stage_dir, repo_id, digest, size, task)
            return digest, size
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "Could not store the object.") from exc

    def _publish(
        self, staged: Path, stage_dir: int, repo_id: str,
        sha256: str, size: int, task: TaskContext | None,
    ) -> None:
        target = self._path(repo_id, sha256)
        with directory_chain(target.parent, create=True) as target_dir:
            check_cancelled(task)
            self._rename_or_reuse(staged, stage_dir, target, target_dir, repo_id, sha256, size)

    def _rename_or_reuse(
        self, staged: Path, stage_dir: int, target: Path, target_dir: int,
        repo_id: str, sha256: str, size: int,
    ) -> bool:
        stage_volume, _ = windows.final_volume_path(stage_dir)
        target_volume, _ = windows.final_volume_path(target_dir)
        if stage_volume != target_volume:
            raise VersionControlError("UNSAFE_PATH", "对象与暂存文件必须在同一卷。")
        try:
            os.rename(staged, target)
        except FileExistsError:
            with self.open_verified(repo_id, sha256, size_bytes=size):
                pass
            return False
        return True

    def publish_staged(self, repo_id: str, staged: StagedObject) -> bool:
        """Publish a durable staged object after PREPARED. No cancellation point."""
        target = self._path(repo_id, staged.sha256)
        staging = RegistrationStaging(self._root)
        operation_id = staging.validate_payload(staged.path)
        try:
            with (
                staging.hold_operation(operation_id) as (_, stage_dir),
                directory_chain(target.parent, create=True) as target_dir,
            ):
                with windows.open_reader(staged.path) as source:
                    self._verify_staged_file(stage_dir, source, staged)
                published = self._rename_or_reuse(
                    staged.path, stage_dir, target, target_dir, repo_id, staged.sha256, staged.size_bytes,
                )
                if published:
                    with self.open_verified(repo_id, staged.sha256, size_bytes=staged.size_bytes) as source:
                        self._verify_managed_file(target_dir, source, target.name)
                        if windows.file_identity(windows.stream_handle(source)) != staged.file_id:
                            raise VersionControlError("STORAGE_ERROR", "无法确认已发布对象身份。")
                return published
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法发布注册对象。") from exc

    def verify_staged(self, staged: StagedObject, task: TaskContext) -> None:
        staging = RegistrationStaging(self._root)
        operation_id = staging.validate_payload(staged.path)
        try:
            with staging.hold_operation(operation_id) as (_, directory), windows.open_reader(staged.path) as source:
                self._verify_staged_file(directory, source, staged)
                if digest_stream(source, task) != (staged.sha256, staged.size_bytes):
                    raise VersionControlError("STORAGE_ERROR", "暂存对象内容已变化。")
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法校验暂存对象。") from exc

    @classmethod
    def _verify_staged_file(cls, directory: int, source: BinaryIO, staged: StagedObject) -> None:
        cls._verify_managed_file(directory, source, staged.path.name)
        if (
            windows.file_identity(windows.stream_handle(source)) != staged.file_id
            or os.fstat(source.fileno()).st_size != staged.size_bytes
        ):
            raise VersionControlError("STORAGE_ERROR", "暂存对象身份或大小已变化。")

    @staticmethod
    def _verify_managed_file(parent: int, stream: BinaryIO, name: str) -> None:
        verify_child(parent, windows.stream_handle(stream), name)
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise VersionControlError("UNSAFE_PATH", "受管对象不能是硬链接。")

    def compensate(
        self, repo_id: str, sha256: str, staged_file_id: str, *, is_referenced: Callable[[], bool],
    ) -> bool:
        """Remove an owned, unreferenced object while the caller excludes reference writes."""
        target = self._path(repo_id, sha256)
        try:
            with directory_chain(target.parent) as directory, windows.open_reader(target, delete=True) as file:
                handle = windows.stream_handle(file)
                self._verify_managed_file(directory, file, target.name)
                if windows.file_identity(handle) != staged_file_id or is_referenced():
                    return False
                windows.delete_on_close(handle)
                return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "无法安全清理发布对象。") from exc
