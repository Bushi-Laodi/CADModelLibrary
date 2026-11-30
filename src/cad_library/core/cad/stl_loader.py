"""STL file sniffing and loading via vtkSTLReader."""

from __future__ import annotations

import logging
import struct
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from cad_library.core.cad.file_checks import check_source_file
from cad_library.core.cad.vtk_errors import VtkErrorCollector
from cad_library.exceptions import CadParseError, ValidationError

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData

logger = logging.getLogger(__name__)

_BINARY_HEADER_BYTES = 84
_BINARY_TRIANGLE_BYTES = 50
_ASCII_HEAD_BYTES = 4096
_ASCII_CHUNK_BYTES = 65536
_SLOW_LOAD_WARN_SECONDS = 2.0
_LARGE_MESH_WARN_TRIANGLES = 200_000


def sniff_stl_kind(source: Path) -> Literal["binary", "ascii"]:
    """Determine whether an STL file is valid binary or ASCII STL.

    Checks the binary STL length formula first because some binary STL files
    begin their 80-byte header with the ASCII word ``solid``.
    """
    try:
        file_size = source.stat().st_size
        with source.open("rb") as handle:
            if file_size >= _BINARY_HEADER_BYTES:
                header = handle.read(_BINARY_HEADER_BYTES)
                if len(header) == _BINARY_HEADER_BYTES:
                    (triangle_count,) = struct.unpack("<I", header[80:84])
                    expected_size = (
                        _BINARY_HEADER_BYTES + _BINARY_TRIANGLE_BYTES * triangle_count
                    )
                    if triangle_count > 0 and expected_size == file_size:
                        return "binary"

            handle.seek(0)
            head = handle.read(_ASCII_HEAD_BYTES)
            if head.startswith(b"\xef\xbb\xbf"):
                head = head[3:]
            stripped = head.lstrip()
            if stripped.lower().startswith(b"solid"):
                # Stream-scan for "facet" with overlap across chunk boundaries.
                if b"facet" in stripped.lower():
                    return "ascii"
                tail = head[-16:].lower()
                while True:
                    chunk = handle.read(_ASCII_CHUNK_BYTES)
                    if not chunk:
                        break
                    window = tail + chunk.lower()
                    if b"facet" in window:
                        return "ascii"
                    tail = window[-16:]
    except (MemoryError, KeyboardInterrupt):
        raise
    except OSError as exc:
        raise CadParseError(f"Failed to read STL file: {source.name}") from exc

    raise CadParseError(f"File is not a valid STL mesh: {source.name}")


def load_stl_polydata(source: Path) -> vtkPolyData:
    """Load a binary or ASCII STL file into an independent vtkPolyData."""
    check_source_file(source, "stl")
    kind = sniff_stl_kind(source)

    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkIOGeometry import vtkSTLReader

    start = time.perf_counter()
    try:
        reader = vtkSTLReader()
        reader.MergingOn()
        reader.SetFileName(str(source))
        with VtkErrorCollector(reader) as collector:
            reader.Update()

        if collector.errors or reader.GetErrorCode() != 0:
            raise CadParseError(f"Failed to parse STL file: {source.name}")

        output = reader.GetOutput()
        if (
            output is None
            or output.GetNumberOfPoints() <= 0
            or output.GetNumberOfPolys() <= 0
        ):
            raise CadParseError(f"STL file contains no valid triangles: {source.name}")

        result = vtkPolyData()
        result.DeepCopy(output)
    except (ValidationError, CadParseError, TypeError, MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.debug("Unexpected VTK error reading STL file %s", source.name, exc_info=True)
        raise CadParseError(f"Failed to read STL file: {source.name}") from exc

    elapsed = time.perf_counter() - start
    n_polys = result.GetNumberOfPolys()
    if elapsed > _SLOW_LOAD_WARN_SECONDS or n_polys > _LARGE_MESH_WARN_TRIANGLES:
        logger.warning(
            "Slow or large STL load: file=%s kind=%s triangles=%d elapsed=%.3fs",
            source.name,
            kind,
            n_polys,
            elapsed,
        )
    else:
        logger.debug(
            "Loaded STL: file=%s kind=%s points=%d triangles=%d elapsed=%.3fs",
            source.name,
            kind,
            result.GetNumberOfPoints(),
            n_polys,
            elapsed,
        )
    return result
