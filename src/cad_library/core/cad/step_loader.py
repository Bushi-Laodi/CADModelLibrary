"""STEP file loading, OCP triangulation, and conversion to vtkPolyData."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from cad_library.core.cad.file_checks import check_source_file
from cad_library.core.cad.mesh_params import MeshParameters, compute_linear_deflection
from cad_library.exceptions import CadParseError, ValidationError

if TYPE_CHECKING:
    from OCP.TopoDS import TopoDS_Shape
    from vtkmodules.vtkCommonDataModel import vtkPolyData

logger = logging.getLogger(__name__)

_STEP_READ_LOCK = threading.Lock()
_SLOW_LOAD_WARN_SECONDS = 2.0
_LARGE_MESH_WARN_TRIANGLES = 200_000


def read_step_shape(source: Path) -> TopoDS_Shape:
    """Read and transfer a STEP file into a non-null OCP TopoDS_Shape.

    Serializes ``ReadFile`` / ``TransferRoots`` / ``OneShape`` via a module lock
    for thread safety.
    """
    check_source_file(source, "step")

    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader

    try:
        with _STEP_READ_LOCK:
            reader = STEPControl_Reader()
            status = reader.ReadFile(str(source))
            if status != IFSelect_RetDone:
                raise CadParseError(f"Failed to parse STEP file: {source.name}")

            transferred = reader.TransferRoots()
            if transferred <= 0:
                raise CadParseError(
                    f"STEP file contains no transferable geometry: {source.name}"
                )

            shape = reader.OneShape()
            if shape is None or shape.IsNull():
                raise CadParseError(
                    f"STEP file produced empty geometry: {source.name}"
                )
            return shape
    except (ValidationError, CadParseError, TypeError, MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.debug("Unexpected OCP error reading STEP file %s", source.name, exc_info=True)
        raise CadParseError(f"Failed to read STEP file: {source.name}") from exc


def triangulate_shape(shape: TopoDS_Shape, params: MeshParameters) -> None:
    """Triangulate an OCP TopoDS_Shape in place using incremental meshing."""
    from OCP.BRepMesh import BRepMesh_IncrementalMesh

    linear_deflection = compute_linear_deflection(shape, params)

    try:
        mesher = BRepMesh_IncrementalMesh(
            shape,
            linear_deflection,
            False,
            params.angular_deflection,
            params.parallel,
        )
        if not mesher.IsDone():
            raise CadParseError("STEP triangulation did not complete.")
    except (CadParseError, MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.debug("Unexpected OCP error during triangulation", exc_info=True)
        raise CadParseError("Failed to triangulate STEP geometry.") from exc


def shape_to_polydata(shape: TopoDS_Shape) -> vtkPolyData:
    """Convert a triangulated OCP TopoDS_Shape to an independent vtkPolyData.

    Uses ``vtkCellArray.SetData(offsets, connectivity)`` (VTK 9.6 non-deprecated API)
    and ``vtkCleanPolyData`` to merge duplicate vertices along face boundaries.
    """
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
    from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
    from vtkmodules.vtkFiltersCore import vtkCleanPolyData

    points_blocks: list[np.ndarray] = []
    triangles_blocks: list[np.ndarray] = []
    vertex_offset = 0
    total_faces = 0
    skipped_faces = 0

    try:
        explorer = TopExp_Explorer(shape, TopAbs_FACE)
        while explorer.More():
            total_faces += 1
            face = TopoDS.Face(explorer.Current())
            location = TopLoc_Location()
            triangulation = BRep_Tool.Triangulation_s(face, location)
            if triangulation is None:
                skipped_faces += 1
                explorer.Next()
                continue

            nb_nodes = triangulation.NbNodes()
            nb_triangles = triangulation.NbTriangles()
            if nb_nodes <= 0 or nb_triangles <= 0:
                skipped_faces += 1
                explorer.Next()
                continue

            transform = location.Transformation()
            face_points = np.empty((nb_nodes, 3), dtype=np.float64)
            for idx in range(1, nb_nodes + 1):
                pt = triangulation.Node(idx).Transformed(transform)
                face_points[idx - 1, 0] = pt.X()
                face_points[idx - 1, 1] = pt.Y()
                face_points[idx - 1, 2] = pt.Z()

            is_reversed = face.Orientation() == TopAbs_REVERSED
            face_tris = np.empty((nb_triangles, 3), dtype=np.int64)
            for idx in range(1, nb_triangles + 1):
                n1, n2, n3 = triangulation.Triangle(idx).Get()
                if is_reversed:
                    face_tris[idx - 1, 0] = vertex_offset + n1 - 1
                    face_tris[idx - 1, 1] = vertex_offset + n3 - 1
                    face_tris[idx - 1, 2] = vertex_offset + n2 - 1
                else:
                    face_tris[idx - 1, 0] = vertex_offset + n1 - 1
                    face_tris[idx - 1, 1] = vertex_offset + n2 - 1
                    face_tris[idx - 1, 2] = vertex_offset + n3 - 1

            points_blocks.append(face_points)
            triangles_blocks.append(face_tris)
            vertex_offset += nb_nodes
            explorer.Next()
    except (CadParseError, MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.debug("Unexpected error extracting triangulation from STEP shape", exc_info=True)
        raise CadParseError("Failed to convert STEP geometry to mesh.") from exc

    if not triangles_blocks:
        raise CadParseError("STEP geometry contains no valid displayable triangles.")

    if skipped_faces > 0:
        logger.warning(
            "Skipped %d/%d STEP faces without triangulation.", skipped_faces, total_faces
        )

    try:
        all_points = np.vstack(points_blocks)
        all_tris = np.vstack(triangles_blocks)
        n_tris = int(all_tris.shape[0])

        raw_polydata = vtkPolyData()
        vtk_points = vtkPoints()
        vtk_points.SetData(numpy_to_vtk(all_points, deep=1))
        raw_polydata.SetPoints(vtk_points)

        offsets = np.arange(0, n_tris * 3 + 1, 3, dtype=np.int64)
        connectivity = np.ascontiguousarray(all_tris.ravel(), dtype=np.int64)
        cell_array = vtkCellArray()
        cell_array.SetData(
            numpy_to_vtkIdTypeArray(offsets, deep=1),
            numpy_to_vtkIdTypeArray(connectivity, deep=1),
        )
        raw_polydata.SetPolys(cell_array)

        cleaner = vtkCleanPolyData()
        cleaner.SetInputData(raw_polydata)
        cleaner.Update()

        cleaned = cleaner.GetOutput()
        if (
            cleaned is None
            or cleaned.GetNumberOfPoints() <= 0
            or cleaned.GetNumberOfPolys() <= 0
        ):
            raise CadParseError("STEP geometry produced an empty mesh after cleanup.")

        result = vtkPolyData()
        result.DeepCopy(cleaned)
        return result
    except (CadParseError, MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.debug("Unexpected error assembling vtkPolyData from STEP", exc_info=True)
        raise CadParseError("Failed to assemble vtkPolyData from STEP geometry.") from exc


def load_step_polydata(
    source: Path,
    params: MeshParameters | None = None,
) -> vtkPolyData:
    """Load a STEP file end-to-end into an independent vtkPolyData."""
    effective_params = params if params is not None else MeshParameters()
    start = time.perf_counter()

    shape = read_step_shape(source)
    triangulate_shape(shape, effective_params)
    polydata = shape_to_polydata(shape)

    elapsed = time.perf_counter() - start
    n_polys = polydata.GetNumberOfPolys()
    if elapsed > _SLOW_LOAD_WARN_SECONDS or n_polys > _LARGE_MESH_WARN_TRIANGLES:
        logger.warning(
            "Slow or large STEP load: file=%s triangles=%d elapsed=%.3fs",
            source.name,
            n_polys,
            elapsed,
        )
    else:
        logger.debug(
            "Loaded STEP: file=%s points=%d triangles=%d elapsed=%.3fs",
            source.name,
            polydata.GetNumberOfPoints(),
            n_polys,
            elapsed,
        )
    return polydata
