import shutil
import struct
from pathlib import Path

import pytest
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkIOGeometry import vtkSTLWriter

from cad_library.core.cad.stl_loader import load_stl_polydata, sniff_stl_kind
from cad_library.exceptions import CadParseError, ValidationError

FIXTURE_STL = Path(__file__).resolve().parents[2] / "fixtures" / "test_sphere.stl"


def test_load_binary_stl_fixture() -> None:
    assert sniff_stl_kind(FIXTURE_STL) == "binary"
    polydata = load_stl_polydata(FIXTURE_STL)
    assert polydata.GetNumberOfPoints() == 762
    assert polydata.GetNumberOfPolys() == 1520
    assert polydata.GetNumberOfVerts() == 0
    assert polydata.GetNumberOfLines() == 0
    assert polydata.GetNumberOfStrips() == 0


def test_load_ascii_stl_generated(tmp_path: Path) -> None:
    ascii_stl = tmp_path / "ascii_sphere.stl"
    source = vtkSphereSource()
    source.SetThetaResolution(8)
    source.SetPhiResolution(8)
    source.Update()

    writer = vtkSTLWriter()
    writer.SetFileTypeToASCII()
    writer.SetFileName(str(ascii_stl))
    writer.SetInputConnection(source.GetOutputPort())
    writer.Write()

    assert sniff_stl_kind(ascii_stl) == "ascii"
    polydata = load_stl_polydata(ascii_stl)
    assert polydata.GetNumberOfPoints() > 0
    assert polydata.GetNumberOfPolys() > 0


def test_binary_stl_starting_with_solid_header(tmp_path: Path) -> None:
    header = b"solid fake_ascii_header" + b"\x00" * (80 - len(b"solid fake_ascii_header"))
    tri_count = struct.pack("<I", 1)
    # 1 triangle: normal (3f) + 3 vertices (9f) + attr (H) = 50 bytes
    tri = struct.pack(
        "<12fH",
        0.0, 0.0, 1.0,
        0.0, 0.0, 0.0,
        1.0, 0.0, 0.0,
        0.0, 1.0, 0.0,
        0,
    )
    bin_stl = tmp_path / "solid_binary.stl"
    bin_stl.write_bytes(header + tri_count + tri)

    assert sniff_stl_kind(bin_stl) == "binary"
    polydata = load_stl_polydata(bin_stl)
    assert polydata.GetNumberOfPoints() == 3
    assert polydata.GetNumberOfPolys() == 1


def test_load_stl_chinese_and_space_path(tmp_path: Path) -> None:
    cn_dir = tmp_path / "中文目录 空格"
    cn_dir.mkdir()
    cn_stl = cn_dir / "测试球体 01.STL"
    shutil.copy2(FIXTURE_STL, cn_stl)

    polydata = load_stl_polydata(cn_stl)
    assert polydata.GetNumberOfPoints() == 762
    assert polydata.GetNumberOfPolys() == 1520


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("garbage.stl", b"not an stl file at all"),
        ("truncated.stl", FIXTURE_STL.read_bytes()[:500]),
        ("empty_ascii.stl", b"solid empty\nendsolid empty\n"),
        ("zero_tri_bin.stl", b"\x00" * 80 + struct.pack("<I", 0)),
    ],
)
def test_load_stl_invalid_content_raises_parse_error(
    tmp_path: Path, name: str, content: bytes
) -> None:
    bad = tmp_path / name
    bad.write_bytes(content)
    with pytest.raises(CadParseError) as exc_info:
        load_stl_polydata(bad)
    assert name in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def test_load_stl_empty_and_missing_raise_validation_error(tmp_path: Path) -> None:
    empty = tmp_path / "empty.stl"
    empty.write_bytes(b"")
    with pytest.raises(ValidationError):
        load_stl_polydata(empty)

    with pytest.raises(ValidationError):
        load_stl_polydata(tmp_path / "missing.stl")
