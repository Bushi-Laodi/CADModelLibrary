import hashlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.core.cad import CadLoader
from cad_library.core.rendering import (
    ThumbnailOptions,
    ThumbnailRenderError,
    ThumbnailRenderer,
)
from cad_library.exceptions import CadLibraryError, CadParseError, ValidationError

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_thumbnail_options_validation() -> None:
    opts = ThumbnailOptions()
    assert opts.size == (256, 256)

    with pytest.raises(ValueError):
        ThumbnailOptions(size=(8, 256))
    with pytest.raises(ValueError):
        ThumbnailOptions(size=(256, 4096))


def test_thumbnail_render_error_inherits_cad_library_error() -> None:
    assert issubclass(ThumbnailRenderError, CadLibraryError)


@pytest.mark.parametrize("fixture", [FIXTURE_STL, FIXTURE_STEP])
def test_offscreen_generate_thumbnail_256x256_png(
    tmp_path: Path, fixture: Path
) -> None:
    before_hash = _sha256(fixture)
    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    out_png = tmp_path / f"{fixture.stem}.png"

    result = renderer.generate_thumbnail(fixture, out_png)

    assert result == out_png
    assert out_png.exists()
    assert out_png.stat().st_size > 0
    assert _sha256(fixture) == before_hash

    # No temporary .tmp.png files left behind.
    assert list(tmp_path.glob("*.tmp.png")) == []

    with Image.open(out_png) as img:
        assert img.format == "PNG"
        assert img.size == (256, 256)
        assert img.mode == "RGB"
        arr = np.asarray(img)
        assert not np.all(arr == arr[0, 0])


def test_render_polydata_overwrites_existing_atomically(tmp_path: Path) -> None:
    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    out_png = tmp_path / "existing.png"
    out_png.write_bytes(b"old-content")

    pd = loader.load_polydata(FIXTURE_STL)
    renderer.render_polydata(pd, out_png)

    with Image.open(out_png) as img:
        assert img.format == "PNG"
        assert img.size == (256, 256)
    assert list(tmp_path.glob("*.tmp.png")) == []


def test_render_polydata_validation_and_empty_mesh(tmp_path: Path) -> None:
    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    pd = loader.load_polydata(FIXTURE_STL)

    with pytest.raises(ValueError):
        renderer.render_polydata(pd, tmp_path / "thumb.jpg")

    with pytest.raises(ThumbnailRenderError):
        renderer.render_polydata(pd, tmp_path / "nonexistent_dir" / "thumb.png")

    with pytest.raises(ThumbnailRenderError):
        renderer.render_polydata(vtkPolyData(), tmp_path / "empty.png")

    assert not (tmp_path / "empty.png").exists()
    assert list(tmp_path.glob("*.tmp.png")) == []


def test_render_failure_cleans_up_temp_file_and_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    pd = loader.load_polydata(FIXTURE_STL)

    out_png = tmp_path / "protected.png"
    out_png.write_bytes(b"original-valid-thumbnail")

    def _failing_replace(src: object, dst: object) -> None:
        raise OSError("Simulated atomic replace failure")

    monkeypatch.setattr("cad_library.core.rendering.thumbnail.os.replace", _failing_replace)

    with pytest.raises(ThumbnailRenderError):
        renderer.render_polydata(pd, out_png)

    # Original file untouched, temporary file cleaned up.
    assert out_png.read_bytes() == b"original-valid-thumbnail"
    assert list(tmp_path.glob("*.tmp.png")) == []


def test_generate_thumbnail_invalid_cad_leaves_no_output_or_temp(
    tmp_path: Path,
) -> None:
    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)

    bad_stl = tmp_path / "broken.stl"
    bad_stl.write_text("not valid stl")
    out_png = tmp_path / "broken.png"

    with pytest.raises(CadParseError):
        renderer.generate_thumbnail(bad_stl, out_png)

    assert not out_png.exists()
    assert list(tmp_path.glob("*.tmp.png")) == []
    # Original CAD file is never deleted.
    assert bad_stl.exists()

    with pytest.raises(ValidationError):
        renderer.generate_thumbnail(tmp_path / "missing.step", out_png)
