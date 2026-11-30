"""Format detection aligned with the public ModelFormat contract."""

from __future__ import annotations

from pathlib import Path

from cad_library.contracts import ModelFormat
from cad_library.exceptions import ValidationError

_EXTENSION_TO_FORMAT: dict[str, ModelFormat] = {
    ".step": "step",
    ".stp": "step",
    ".stl": "stl",
}


def detect_format(source: Path) -> ModelFormat:
    """Resolve a CAD file path to its normalized ModelFormat.

    Follows INTERFACES.md: case-insensitive extension matching where
    ``.step`` and ``.stp`` normalize to ``"step"`` and ``.stl`` to ``"stl"``.
    """
    if not isinstance(source, Path):
        raise TypeError("source must be a pathlib.Path instance.")

    suffix = source.suffix.lower()
    detected = _EXTENSION_TO_FORMAT.get(suffix)
    if detected is None:
        raise ValidationError(f"Unsupported CAD file format: {source.name}")
    return detected
