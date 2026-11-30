"""Context manager for capturing VTK ErrorEvent / WarningEvent callbacks."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vtkmodules.vtkCommonCore import vtkObject

logger = logging.getLogger(__name__)


class VtkErrorCollector:
    """Attach observers to a VTK object to collect errors during execution."""

    def __init__(self, vtk_object: vtkObject) -> None:
        self._vtk_object = vtk_object
        self._errors: list[str] = []
        self._warnings: list[str] = []
        self._error_tag: int | None = None
        self._warning_tag: int | None = None

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    def _on_error(self, obj: object, event: str) -> None:
        class_name = getattr(obj, "GetClassName", lambda: type(obj).__name__)()
        msg = f"{class_name}: {event}"
        self._errors.append(msg)
        logger.debug("Captured VTK error event: %s", msg)

    def _on_warning(self, obj: object, event: str) -> None:
        class_name = getattr(obj, "GetClassName", lambda: type(obj).__name__)()
        msg = f"{class_name}: {event}"
        self._warnings.append(msg)
        logger.debug("Captured VTK warning event: %s", msg)

    def __enter__(self) -> VtkErrorCollector:
        self._error_tag = int(self._vtk_object.AddObserver("ErrorEvent", self._on_error))
        self._warning_tag = int(
            self._vtk_object.AddObserver("WarningEvent", self._on_warning)
        )
        return self

    def __exit__(self, *exc: object) -> None:
        if self._error_tag is not None:
            self._vtk_object.RemoveObserver(self._error_tag)
            self._error_tag = None
        if self._warning_tag is not None:
            self._vtk_object.RemoveObserver(self._warning_tag)
            self._warning_tag = None
