from pathlib import Path

import pytest

from cad_library.core.cad.file_checks import check_source_file
from cad_library.exceptions import ValidationError


def test_check_source_file_valid(tmp_path: Path) -> None:
    sample = tmp_path / "sample.STEP"
    sample.write_bytes(b"ISO-10303-21;")
    check_source_file(sample, "step")


def test_check_source_file_missing_does_not_leak_abs_path(tmp_path: Path) -> None:
    missing = tmp_path / "missing_part.step"
    with pytest.raises(ValidationError) as exc_info:
        check_source_file(missing, "step")
    msg = str(exc_info.value)
    assert "missing_part.step" in msg
    assert str(tmp_path) not in msg


def test_check_source_file_directory(tmp_path: Path) -> None:
    folder = tmp_path / "dir.step"
    folder.mkdir()
    with pytest.raises(ValidationError) as exc_info:
        check_source_file(folder, "step")
    assert str(tmp_path) not in str(exc_info.value)


def test_check_source_file_empty(tmp_path: Path) -> None:
    empty = tmp_path / "empty.stl"
    empty.write_bytes(b"")
    with pytest.raises(ValidationError) as exc_info:
        check_source_file(empty, "stl")
    assert "empty.stl" in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def test_check_source_file_format_mismatch(tmp_path: Path) -> None:
    stl = tmp_path / "wrong.stl"
    stl.write_bytes(b"solid x\n")
    with pytest.raises(ValidationError) as exc_info:
        check_source_file(stl, "step")
    assert str(tmp_path) not in str(exc_info.value)


def test_check_source_file_non_path() -> None:
    with pytest.raises(TypeError):
        check_source_file("x.stl", "stl")  # type: ignore[arg-type]
