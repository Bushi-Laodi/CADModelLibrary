"""VTK scene management (Qt-free) shared by preview and thumbnail rendering."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cad_library.core.rendering.vtk_setup import ensure_vtk_rendering

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersCore import vtkPolyDataNormals
    from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer


def _validate_rgb(name: str, color: tuple[float, float, float]) -> None:
    if len(color) != 3:
        raise ValueError(f"{name} must be a 3-tuple of RGB floats.")
    for channel in color:
        if isinstance(channel, bool) or not isinstance(channel, (int, float)):
            raise ValueError(f"{name} channels must be numbers in [0.0, 1.0].")
        if not math.isfinite(channel) or not (0.0 <= float(channel) <= 1.0):
            raise ValueError(f"{name} channels must be in [0.0, 1.0].")


def _validate_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number.")


@dataclass(frozen=True)
class SceneStyle:
    """Visual styling shared between interactive preview and thumbnail rendering."""

    model_color: tuple[float, float, float] = (0.7, 0.8, 0.9)
    background: tuple[float, float, float] = (0.15, 0.15, 0.18)
    azimuth_deg: float = 30.0
    elevation_deg: float = 20.0
    feature_angle_deg: float = 30.0

    def __post_init__(self) -> None:
        _validate_rgb("model_color", self.model_color)
        _validate_rgb("background", self.background)
        _validate_finite("azimuth_deg", self.azimuth_deg)
        _validate_finite("elevation_deg", self.elevation_deg)
        _validate_finite("feature_angle_deg", self.feature_angle_deg)
        if not (0.0 <= self.feature_angle_deg <= 180.0):
            raise ValueError("feature_angle_deg must be in [0.0, 180.0].")


class ModelScene:
    """Manages a single vtkRenderer and the active model Actor pipeline.

    Must be constructed and used on the GUI thread. Does not own a render window.
    """

    def __init__(self, style: SceneStyle = SceneStyle()) -> None:
        ensure_vtk_rendering()
        from vtkmodules.vtkRenderingCore import vtkRenderer

        self._style = style
        self._renderer: vtkRenderer = vtkRenderer()
        self._renderer.SetBackground(*style.background)
        self._normals: vtkPolyDataNormals | None = None
        self._mapper: vtkPolyDataMapper | None = None
        self._actor: vtkActor | None = None

    @property
    def renderer(self) -> vtkRenderer:
        return self._renderer

    @property
    def style(self) -> SceneStyle:
        return self._style

    def has_model(self) -> bool:
        return self._actor is not None

    def set_polydata(self, polydata: vtkPolyData) -> None:
        """Display ``polydata`` in the scene, releasing any previous Actor."""
        from vtkmodules.vtkCommonDataModel import vtkPolyData as VtkPolyData
        from vtkmodules.vtkFiltersCore import vtkPolyDataNormals
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

        if not isinstance(polydata, VtkPolyData):
            raise TypeError("polydata must be a vtkPolyData instance.")
        if polydata.GetNumberOfPoints() <= 0 or polydata.GetNumberOfPolys() <= 0:
            raise ValueError("Cannot display an empty vtkPolyData.")

        # Release previous actor and pipeline references before attaching new ones.
        self.clear()

        normals = vtkPolyDataNormals()
        normals.SetInputData(polydata)
        normals.ComputePointNormalsOn()
        normals.SplittingOn()
        normals.SetFeatureAngle(self._style.feature_angle_deg)
        normals.ConsistencyOn()
        normals.AutoOrientNormalsOff()
        normals.Update()

        mapper = vtkPolyDataMapper()
        mapper.SetInputConnection(normals.GetOutputPort())

        actor = vtkActor()
        actor.SetMapper(mapper)
        prop = actor.GetProperty()
        prop.SetColor(*self._style.model_color)
        prop.SetInterpolationToPhong()

        self._renderer.AddActor(actor)
        self._normals = normals
        self._mapper = mapper
        self._actor = actor

    def clear(self) -> None:
        """Remove the current model actor and release pipeline references."""
        if self._actor is not None:
            self._renderer.RemoveActor(self._actor)
        self._actor = None
        self._mapper = None
        self._normals = None

    def reset_camera(self) -> None:
        """Frame the active model with the configured default viewing angles."""
        self._renderer.ResetCamera()
        camera = self._renderer.GetActiveCamera()
        if camera is not None and self._actor is not None:
            camera.Azimuth(self._style.azimuth_deg)
            camera.Elevation(self._style.elevation_deg)
            camera.OrthogonalizeViewUp()
        self._renderer.ResetCameraClippingRange()
