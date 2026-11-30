import math

import pytest
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.TopoDS import TopoDS_Compound

from cad_library.core.cad.mesh_params import MeshParameters, compute_linear_deflection


def test_mesh_parameters_defaults_and_validation() -> None:
    params = MeshParameters()
    assert params.relative_linear_deflection == 0.001
    assert params.min_linear_deflection == 1e-3
    assert params.max_linear_deflection == 1.0
    assert params.angular_deflection == 0.5
    assert params.parallel is True

    with pytest.raises(ValueError):
        MeshParameters(relative_linear_deflection=0.0)
    with pytest.raises(ValueError):
        MeshParameters(min_linear_deflection=-0.1)
    with pytest.raises(ValueError):
        MeshParameters(max_linear_deflection=float("nan"))
    with pytest.raises(ValueError):
        MeshParameters(min_linear_deflection=2.0, max_linear_deflection=1.0)
    with pytest.raises(ValueError):
        MeshParameters(angular_deflection=float("inf"))


def test_compute_linear_deflection_clamping() -> None:
    box = BRepPrimAPI_MakeBox(40.0, 30.0, 20.0).Shape()
    expected_diag = math.sqrt(40.0**2 + 30.0**2 + 20.0**2)

    params_mid = MeshParameters(
        relative_linear_deflection=0.01,
        min_linear_deflection=0.01,
        max_linear_deflection=10.0,
    )
    assert compute_linear_deflection(box, params_mid) == pytest.approx(
        expected_diag * 0.01, rel=1e-3
    )

    params_min = MeshParameters(
        relative_linear_deflection=1e-6,
        min_linear_deflection=0.05,
        max_linear_deflection=1.0,
    )
    assert compute_linear_deflection(box, params_min) == pytest.approx(0.05)

    params_max = MeshParameters(
        relative_linear_deflection=1.0,
        min_linear_deflection=0.01,
        max_linear_deflection=0.5,
    )
    assert compute_linear_deflection(box, params_max) == pytest.approx(0.5)


def test_compute_linear_deflection_void_box_falls_back_to_min() -> None:
    empty_shape = TopoDS_Compound()
    params = MeshParameters(min_linear_deflection=0.02, max_linear_deflection=1.0)
    assert compute_linear_deflection(empty_shape, params) == pytest.approx(0.02)
