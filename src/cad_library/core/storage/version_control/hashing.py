"""Chunked SHA-256 calculation, optionally copying the same bytes to staging."""

from hashlib import sha256
import os
from pathlib import Path
from typing import BinaryIO

from cad_library.contracts import TaskContext, TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.paths import directory_chain, local_path
from cad_library.exceptions import VersionControlError

CHUNK_SIZE = 1024 * 1024


def check_cancelled(task: TaskContext | None) -> None:
    if task is not None and task.is_cancelled():
        raise VersionControlError("CANCELLED", "The operation was cancelled.")


def digest_stream(
    source: BinaryIO, task: TaskContext | None = None, *,
    output: BinaryIO | None = None, phase: str = "hash",
) -> tuple[str, int]:
    """Hash an open file and report bytes actually read."""
    try:
        check_cancelled(task)
        before = os.fstat(source.fileno())
        digest = sha256()
        size = 0
        if task is not None:
            task.report_progress(TaskProgress(phase, 0, before.st_size, "bytes"))
        while True:
            check_cancelled(task)
            chunk = source.read(CHUNK_SIZE)
            if not chunk:
                break
            if output is not None:
                output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
            if task is not None:
                task.report_progress(TaskProgress(phase, size, before.st_size, "bytes"))
        check_cancelled(task)
        after = os.fstat(source.fileno())
        if size != before.st_size or size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise VersionControlError("STORAGE_ERROR", "The file changed during hashing.")
        return digest.hexdigest(), size
    except OSError as exc:
        raise VersionControlError("STORAGE_ERROR", "Could not process file contents.") from exc


def hash_file(path: Path, task: TaskContext | None = None) -> tuple[str, int]:
    """Calculate SHA-256 and size using a protected read handle."""
    local_path(path)
    check_cancelled(task)
    try:
        with directory_chain(path.parent), windows.open_reader(path) as source:
            return digest_stream(source, task)
    except OSError as exc:
        raise VersionControlError("STORAGE_ERROR", "Could not open the file for hashing.") from exc
