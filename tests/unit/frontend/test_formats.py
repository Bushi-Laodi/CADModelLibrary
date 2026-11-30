from pathlib import Path

import pytest

from cad_library.core.cad.formats import detect_format
from cad_library.exceptions import ValidationError


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("part.step", "step"),
        ("PART.STEP", "step"),
        ("assembly.Stp", "step"),
        ("bracket.STP", "step"),
        ("mesh.stl", "stl"),
        ("MESH.STL", "stl"),
    ],
)
def test_detect_format_valid_extensions(filename: str, expected: str) -> None:
    assert detect_format(Path(filename)) == expected


@pytest.mark.parametrize(
    "filename",
    [
        "model.obj",
        "model",
        "model.step.bak",
        ".stl",
        ".step",
        "archive.iges",
    ],
)
def test_detect_format_rejects_unsupported(filename: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        detect_format(Path(filename))
    assert filename in str(exc_info.value)


def test_detect_format_rejects_non_path() -> None:
    with pytest.raises(TypeError):
        detect_format("part.step")  # type: ignore[arg-type]
