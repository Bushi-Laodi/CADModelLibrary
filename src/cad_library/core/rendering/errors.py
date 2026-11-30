"""Rendering-private exceptions (does not modify shared exceptions.py)."""

from __future__ import annotations

from cad_library.exceptions import CadLibraryError


class ThumbnailRenderError(CadLibraryError):
    """Raised when offscreen rendering or PNG thumbnail generation fails."""
