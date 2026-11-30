from pathlib import Path

import pytest
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.core.cad import CadLoader
from cad_library.core.rendering import ModelScene, SceneStyle

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


def test_scene_initialization() -> None:
    style = SceneStyle()
    scene = ModelScene(style)

    assert scene.renderer is not None
    assert scene.has_model() is False
    assert scene.renderer.GetActors().GetNumberOfItems() == 0
    assert scene.renderer.GetBackground() == pytest.approx(style.background)


def test_scene_set_polydata_and_replace_keeps_single_renderer_and_actor() -> None:
    loader = CadLoader()
    step_pd = loader.load_polydata(FIXTURE_STEP)
    stl_pd = loader.load_polydata(FIXTURE_STL)

    scene = ModelScene()
    renderer_id = id(scene.renderer)

    scene.set_polydata(step_pd)
    assert scene.has_model() is True
    assert id(scene.renderer) == renderer_id
    assert scene.renderer.GetActors().GetNumberOfItems() == 1
    first_actor = scene.renderer.GetActors().GetLastActor()

    scene.set_polydata(stl_pd)
    assert scene.has_model() is True
    assert id(scene.renderer) == renderer_id
    assert scene.renderer.GetActors().GetNumberOfItems() == 1
    second_actor = scene.renderer.GetActors().GetLastActor()
    assert second_actor is not first_actor


def test_scene_clear_is_idempotent() -> None:
    loader = CadLoader()
    scene = ModelScene()
    scene.set_polydata(loader.load_polydata(FIXTURE_STEP))
    assert scene.has_model() is True

    scene.clear()
    assert scene.has_model() is False
    assert scene.renderer.GetActors().GetNumberOfItems() == 0

    # Calling clear() again on an empty scene must not error.
    scene.clear()
    assert scene.has_model() is False
    assert scene.renderer.GetActors().GetNumberOfItems() == 0


def test_scene_reset_camera_frames_model_and_handles_empty() -> None:
    loader = CadLoader()
    scene = ModelScene()

    # Empty scene reset must succeed.
    scene.reset_camera()

    step_pd = loader.load_polydata(FIXTURE_STEP)
    scene.set_polydata(step_pd)
    scene.reset_camera()

    focal = scene.renderer.GetActiveCamera().GetFocalPoint()
    # block.step bounds are (0..40, 0..30, 0..20) -> center (20, 15, 10).
    assert focal == pytest.approx((20.0, 15.0, 10.0), abs=1e-2)


def test_scene_rejects_empty_and_invalid_polydata() -> None:
    scene = ModelScene()

    with pytest.raises(ValueError):
        scene.set_polydata(vtkPolyData())
    assert scene.has_model() is False

    with pytest.raises(TypeError):
        scene.set_polydata("not_polydata")  # type: ignore[arg-type]


def test_scene_consecutive_multiple_models() -> None:
    loader = CadLoader()
    step_pd = loader.load_polydata(FIXTURE_STEP)
    stl_pd = loader.load_polydata(FIXTURE_STL)

    scene = ModelScene()
    original_renderer = scene.renderer
    for idx in range(6):
        scene.set_polydata(step_pd if idx % 2 == 0 else stl_pd)
        scene.reset_camera()
        assert scene.has_model() is True
        assert scene.renderer is original_renderer
        assert scene.renderer.GetActors().GetNumberOfItems() == 1

    scene.clear()
    assert scene.has_model() is False
    assert scene.renderer.GetActors().GetNumberOfItems() == 0


def test_scene_style_validation() -> None:
    with pytest.raises(ValueError):
        SceneStyle(model_color=(1.5, 0.0, 0.0))
    with pytest.raises(ValueError):
        SceneStyle(feature_angle_deg=200.0)
