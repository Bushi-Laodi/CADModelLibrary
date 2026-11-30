from concurrent.futures import ThreadPoolExecutor
from inspect import signature
from pathlib import Path

import pytest

from cad_library.contracts import CadLoaderPort
from cad_library.core.cad import CadLoader, MeshParameters
from cad_library.exceptions import CadParseError, ValidationError

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


def test_cad_loader_matches_public_port_signature() -> None:
    port_sig = signature(CadLoaderPort.validate)
    impl_sig = signature(CadLoader.validate)
    assert list(impl_sig.parameters.keys()) == list(port_sig.parameters.keys())
    assert impl_sig.parameters["source"].annotation in (Path, "Path")
    assert impl_sig.return_annotation in (None, "None")


def test_cad_loader_validate_and_load_polydata() -> None:
    loader = CadLoader(MeshParameters())
    loader.validate(FIXTURE_STEP)
    loader.validate(FIXTURE_STL)

    step_pd = loader.load_polydata(FIXTURE_STEP)
    assert step_pd.GetNumberOfPoints() == 8
    assert step_pd.GetNumberOfPolys() == 12

    stl_pd = loader.load_polydata(FIXTURE_STL)
    assert stl_pd.GetNumberOfPoints() == 762
    assert stl_pd.GetNumberOfPolys() == 1520


def test_cad_loader_rejects_invalid_files(tmp_path: Path) -> None:
    loader = CadLoader()

    unsupported = tmp_path / "part.obj"
    unsupported.write_text("v 0 0 0\n")
    with pytest.raises(ValidationError):
        loader.validate(unsupported)

    corrupt_step = tmp_path / "corrupt.step"
    corrupt_step.write_text("bad step")
    with pytest.raises(CadParseError):
        loader.validate(corrupt_step)

    corrupt_stl = tmp_path / "corrupt.stl"
    corrupt_stl.write_text("bad stl")
    with pytest.raises(CadParseError):
        loader.validate(corrupt_stl)


def test_cad_loader_concurrent_validate_and_load() -> None:
    loader = CadLoader()
    targets = [FIXTURE_STEP, FIXTURE_STL] * 4

    def _run(path: Path) -> tuple[str, int, int]:
        loader.validate(path)
        pd = loader.load_polydata(path)
        return path.suffix.lower(), pd.GetNumberOfPoints(), pd.GetNumberOfPolys()

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(_run, targets))

    assert len(results) == 8
    for suffix, pts, polys in results:
        if suffix == ".step":
            assert (pts, polys) == (8, 12)
        else:
            assert (pts, polys) == (762, 1520)
