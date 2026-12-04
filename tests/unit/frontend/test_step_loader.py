import hashlib
import shutil
from pathlib import Path

import pytest

from cad_library.core.cad.step_loader import load_step_polydata
from cad_library.exceptions import CadParseError, ValidationError

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_load_step_fixture_and_source_unmodified() -> None:
    before = _sha256(FIXTURE_STEP)
    polydata = load_step_polydata(FIXTURE_STEP)
    after = _sha256(FIXTURE_STEP)

    assert before == after
    assert polydata.GetNumberOfPoints() == 8
    assert polydata.GetNumberOfPolys() == 12
    assert polydata.GetNumberOfVerts() == 0
    assert polydata.GetNumberOfLines() == 0
    assert polydata.GetNumberOfStrips() == 0


def test_load_step_case_insensitive_stp_and_chinese_path(tmp_path: Path) -> None:
    cn_dir = tmp_path / "中文路径 空格测试"
    cn_dir.mkdir()
    stp_copy = cn_dir / "测试零件 01.Stp"
    shutil.copy2(FIXTURE_STEP, stp_copy)

    polydata = load_step_polydata(stp_copy)
    assert polydata.GetNumberOfPoints() == 8
    assert polydata.GetNumberOfPolys() == 12


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("garbage.step", b"hello not a step file"),
        ("truncated.step", FIXTURE_STEP.read_bytes()[:2000]),
        ("stl_disguised.step", FIXTURE_STL.read_bytes()),
    ],
)
def test_load_step_invalid_content_raises_parse_error(
    tmp_path: Path, name: str, content: bytes
) -> None:
    bad = tmp_path / name
    bad.write_bytes(content)
    with pytest.raises(CadParseError) as exc_info:
        load_step_polydata(bad)
    assert name in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def test_load_step_empty_missing_and_dir_raise_validation_error(tmp_path: Path) -> None:
    empty = tmp_path / "empty.step"
    empty.write_bytes(b"")
    with pytest.raises(ValidationError):
        load_step_polydata(empty)

    with pytest.raises(ValidationError):
        load_step_polydata(tmp_path / "missing.step")

    folder = tmp_path / "folder.step"
    folder.mkdir()
    with pytest.raises(ValidationError):
        load_step_polydata(folder)
