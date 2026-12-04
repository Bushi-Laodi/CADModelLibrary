"""Immutable, repository-local objects containing complete original bytes."""

from collections.abc import Iterator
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
    directory_chain, local_path, object_relative_path, regular_file,
)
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
            with directory_chain(path.parent), windows.open_reader(path) as source:
                if os.fstat(source.fileno()).st_nlink != 1:
                    raise VersionControlError("UNSAFE_PATH", "Managed objects cannot be hard links.")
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
            stage_volume, _ = windows.final_volume_path(stage_dir)
            target_volume, _ = windows.final_volume_path(target_dir)
            if stage_volume != target_volume:
                raise VersionControlError("UNSAFE_PATH", "Objects must be staged on the destination volume.")
            check_cancelled(task)
            try:
                os.rename(staged, target)
            except FileExistsError:
                # Once the publish attempt begins, report its actual result.
                with self.open_verified(repo_id, sha256, size_bytes=size):
                    pass
