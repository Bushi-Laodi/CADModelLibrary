"""File-level pre-checks for CAD source inputs."""

from __future__ import annotations

from pathlib import Path

from cad_library.contracts import ModelFormat
from cad_library.core.cad.formats import detect_format
from cad_library.exceptions import ValidationError


def check_source_file(source: Path, expected: ModelFormat) -> None:
    """Validate file existence, readability, non-zero size, and expected format.

    Error messages intentionally include only ``source.name`` to avoid leaking
    absolute host paths.
    """
    if not isinstance(source, Path):
        raise TypeError("source must be a pathlib.Path instance.")

    if not source.exists():
        raise ValidationError(f"CAD file does not exist: {source.name}")

    if not source.is_file():
        raise ValidationError(f"CAD path is not a regular file: {source.name}")

    try:
        with source.open("rb") as handle:
            first_byte = handle.read(1)
    except OSError as exc:
        raise ValidationError(f"CAD file cannot be read: {source.name}") from exc

    if len(first_byte) == 0:
        raise ValidationError(f"CAD file is empty: {source.name}")

    actual = detect_format(source)
    if actual != expected:
        raise ValidationError(
            f"CAD file format mismatch for {source.name}: expected {expected}, got {actual}."
        )
