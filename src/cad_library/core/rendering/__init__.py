"""Model rendering package."""

from cad_library.core.rendering.errors import ThumbnailRenderError
from cad_library.core.rendering.scene import ModelScene, SceneStyle
from cad_library.core.rendering.thumbnail import ThumbnailOptions, ThumbnailRenderer
from cad_library.core.rendering.vtk_setup import ensure_vtk_rendering

__all__ = [
    "ModelScene",
    "SceneStyle",
    "ThumbnailOptions",
    "ThumbnailRenderError",
    "ThumbnailRenderer",
    "ensure_vtk_rendering",
]
