"""Centralized one-time VTK rendering factory initialization."""

from __future__ import annotations

_INITIALIZED = False


def ensure_vtk_rendering() -> None:
    """Register VTK OpenGL2 and interaction style object factories once.

    Idempotent. Propagates ``ImportError`` if required VTK rendering backends
    are unavailable in the environment.
    """
    global _INITIALIZED
    if _INITIALIZED:
        return

    import vtkmodules.vtkInteractionStyle  # noqa: F401
    import vtkmodules.vtkRenderingOpenGL2  # noqa: F401

    _INITIALIZED = True
