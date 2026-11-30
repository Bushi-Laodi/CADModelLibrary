"""Unified CAD loader satisfying contracts.CadLoaderPort."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from cad_library.core.cad.formats import detect_format
from cad_library.core.cad.mesh_params import MeshParameters
from cad_library.core.cad.step_loader import load_step_polydata
from cad_library.core.cad.stl_loader import load_stl_polydata

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData


class CadLoader:
    """Stateless CAD loader supporting STEP and STL files.

    Structurally satisfies ``cad_library.contracts.CadLoaderPort`` via
    ``validate(self, source: Path) -> None``.
    """

    def __init__(self, mesh_params: MeshParameters | None = None) -> None:
        self._mesh_params = mesh_params if mesh_params is not None else MeshParameters()

    @property
    def mesh_params(self) -> MeshParameters:
        return self._mesh_params

    def validate(self, source: Path) -> None:
        """Validate a CAD file by running the full parse and mesh pipeline."""
        _ = self.load_polydata(source)

    def load_polydata(self, source: Path) -> vtkPolyData:
        """Load a STEP or STL file into an independent vtkPolyData."""
        model_format = detect_format(source)
        if model_format == "step":
            return load_step_polydata(source, self._mesh_params)
        return load_stl_polydata(source)
