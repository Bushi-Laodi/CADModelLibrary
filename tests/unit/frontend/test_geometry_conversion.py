from pathlib import Path

import pytest
from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeSphere
from OCP.gp import gp_Trsf, gp_Vec
from vtkmodules.vtkFiltersCore import vtkMassProperties

from cad_library.core.cad.mesh_params import MeshParameters
from cad_library.core.cad.step_loader import (
    read_step_shape,
    shape_to_polydata,
    triangulate_shape,
)

FIXTURE_STEP = Path(__file__).resolve().parents[2] / "fixtures" / "block.step"


def test_block_step_bounds_and_positive_volume() -> None:
    shape = read_step_shape(FIXTURE_STEP)
    triangulate_shape(shape, MeshParameters())
    polydata = shape_to_polydata(shape)

    assert polydata.GetNumberOfPoints() == 8
    assert polydata.GetNumberOfPolys() == 12

    bounds = polydata.GetBounds()
    assert bounds == pytest.approx((0.0, 40.0, 0.0, 30.0, 0.0, 20.0), abs=1e-4)

    mass = vtkMassProperties()
    mass.SetInputData(polydata)
    mass.Update()
    assert mass.GetVolume() == pytest.approx(40.0 * 30.0 * 20.0, rel=1e-3)


def test_translated_shape_preserves_location_transform() -> None:
    box = BRepPrimAPI_MakeBox(10.0, 20.0, 30.0).Shape()
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(100.0, -50.0, 25.0))
    moved = BRepBuilderAPI_Transform(box, trsf, False).Shape()

    triangulate_shape(moved, MeshParameters())
    polydata = shape_to_polydata(moved)
    bounds = polydata.GetBounds()
    assert bounds == pytest.approx((100.0, 110.0, -50.0, -30.0, 25.0, 55.0), abs=1e-4)


def test_finer_mesh_parameters_produce_at_least_as_many_triangles() -> None:
    coarse_shape = BRepPrimAPI_MakeSphere(20.0).Shape()
    fine_shape = BRepPrimAPI_MakeSphere(20.0).Shape()

    coarse_params = MeshParameters(
        relative_linear_deflection=0.05,
        min_linear_deflection=0.5,
        max_linear_deflection=5.0,
        angular_deflection=0.8,
    )
    fine_params = MeshParameters(
        relative_linear_deflection=0.005,
        min_linear_deflection=0.05,
        max_linear_deflection=0.5,
        angular_deflection=0.2,
    )

    triangulate_shape(coarse_shape, coarse_params)
    triangulate_shape(fine_shape, fine_params)

    coarse_pd = shape_to_polydata(coarse_shape)
    fine_pd = shape_to_polydata(fine_shape)
    assert fine_pd.GetNumberOfPolys() > coarse_pd.GetNumberOfPolys()
