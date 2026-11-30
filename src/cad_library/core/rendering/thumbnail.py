"""Offscreen PNG thumbnail rendering via VTK."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import numpy as np

from cad_library.core.cad.vtk_errors import VtkErrorCollector
from cad_library.core.rendering.errors import ThumbnailRenderError
from cad_library.core.rendering.scene import ModelScene, SceneStyle
from cad_library.core.rendering.vtk_setup import ensure_vtk_rendering

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from cad_library.core.cad.loader import CadLoader

logger = logging.getLogger(__name__)

_MIN_DIM = 16
_MAX_DIM = 2048


@dataclass(frozen=True)
class ThumbnailOptions:
    """Configuration for PNG thumbnail generation (v1 default: 256x256)."""

    size: tuple[int, int] = (256, 256)
    style: SceneStyle = SceneStyle()

    def __post_init__(self) -> None:
        if len(self.size) != 2:
            raise ValueError("size must be a (width, height) 2-tuple.")
        width, height = self.size
        for name, value in (("width", width), ("height", height)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Thumbnail {name} must be an integer.")
            if not (_MIN_DIM <= value <= _MAX_DIM):
                raise ValueError(
                    f"Thumbnail {name} must be between {_MIN_DIM} and {_MAX_DIM}."
                )


class ThumbnailRenderer:
    """Renders CAD models to 256x256 RGB PNG files using offscreen VTK.

    Rendering methods must be called on the GUI thread. Failures never modify
    or delete original CAD files and always clean up temporary PNG outputs.
    """

    def __init__(
        self,
        loader: CadLoader,
        options: ThumbnailOptions = ThumbnailOptions(),
    ) -> None:
        self._loader = loader
        self._options = options

    @property
    def options(self) -> ThumbnailOptions:
        return self._options

    def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path:
        """Render ``polydata`` offscreen and atomically publish a PNG at ``output``."""
        if not isinstance(output, Path):
            raise TypeError("output must be a pathlib.Path instance.")
        if output.suffix.lower() != ".png":
            raise ValueError(f"Thumbnail output must have .png suffix: {output.name}")
        if not output.parent.exists() or not output.parent.is_dir():
            raise ThumbnailRenderError(
                f"Thumbnail output directory does not exist for: {output.name}"
            )

        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkCommonDataModel import vtkPolyData as VtkPolyData
        from vtkmodules.vtkIOImage import vtkPNGWriter
        from vtkmodules.vtkRenderingCore import vtkRenderWindow, vtkWindowToImageFilter

        if not isinstance(polydata, VtkPolyData):
            raise ThumbnailRenderError("Invalid mesh object for thumbnail rendering.")
        if polydata.GetNumberOfPoints() <= 0 or polydata.GetNumberOfPolys() <= 0:
            raise ThumbnailRenderError("Cannot render thumbnail for empty mesh.")

        ensure_vtk_rendering()

        width, height = self._options.size
        tmp_path = output.parent / f".{output.stem}.{uuid4().hex}.tmp.png"
        scene: ModelScene | None = None
        render_window: vtkRenderWindow | None = None

        try:
            scene = ModelScene(self._options.style)
            scene.set_polydata(polydata)
            scene.reset_camera()

            render_window = vtkRenderWindow()
            render_window.SetOffScreenRendering(1)
            render_window.AddRenderer(scene.renderer)
            render_window.SetSize(width, height)

            with VtkErrorCollector(render_window) as rw_errors:
                render_window.Render()
            if rw_errors.errors:
                raise ThumbnailRenderError(
                    f"Offscreen rendering failed for: {output.name}"
                )

            w2i = vtkWindowToImageFilter()
            w2i.SetInput(render_window)
            w2i.SetInputBufferTypeToRGB()
            w2i.ReadFrontBufferOff()
            with VtkErrorCollector(w2i) as w2i_errors:
                w2i.Update()
            if w2i_errors.errors:
                raise ThumbnailRenderError(
                    f"Failed to capture rendered image for: {output.name}"
                )

            image_data = w2i.GetOutput()
            if image_data is None:
                raise ThumbnailRenderError("Captured thumbnail image is empty.")

            dims = image_data.GetDimensions()
            if dims[0] != width or dims[1] != height:
                raise ThumbnailRenderError(
                    f"Unexpected thumbnail dimensions: {dims[0]}x{dims[1]}"
                )

            scalars = image_data.GetPointData().GetScalars()
            if scalars is None or scalars.GetNumberOfTuples() == 0:
                raise ThumbnailRenderError("Captured thumbnail contains no pixel data.")

            pixels = vtk_to_numpy(scalars)
            if pixels.size == 0 or np.all(pixels == pixels[0]):
                raise ThumbnailRenderError(
                    f"Rendered thumbnail image is blank for: {output.name}"
                )

            writer = vtkPNGWriter()
            writer.SetFileName(str(tmp_path))
            writer.SetInputConnection(w2i.GetOutputPort())
            with VtkErrorCollector(writer) as writer_errors:
                writer.Write()

            if (
                writer_errors.errors
                or writer.GetErrorCode() != 0
                or not tmp_path.exists()
                or tmp_path.stat().st_size <= 0
            ):
                raise ThumbnailRenderError(
                    f"Failed to write PNG thumbnail: {output.name}"
                )

            os.replace(tmp_path, output)
            return output
        except (ThumbnailRenderError, ValueError, TypeError, MemoryError, KeyboardInterrupt):
            raise
        except Exception as exc:
            logger.debug(
                "Unexpected error rendering thumbnail %s", output.name, exc_info=True
            )
            raise ThumbnailRenderError(
                f"Thumbnail rendering failed for: {output.name}"
            ) from exc
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    logger.warning(
                        "Failed to remove temporary thumbnail file: %s", tmp_path.name
                    )
            if scene is not None:
                scene.clear()
            if render_window is not None:
                if scene is not None:
                    render_window.RemoveRenderer(scene.renderer)
                render_window.Finalize()

    def generate_thumbnail(self, source: Path, output: Path) -> Path:
        """Load ``source`` via CadLoader and render its PNG thumbnail to ``output``."""
        polydata = self._loader.load_polydata(source)
        return self.render_polydata(polydata, output)
