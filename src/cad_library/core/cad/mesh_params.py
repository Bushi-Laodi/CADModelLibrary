"""Tessellation parameters and adaptive linear deflection calculation."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cad_library.exceptions import CadParseError

if TYPE_CHECKING:
    from OCP.TopoDS import TopoDS_Shape

logger = logging.getLogger(__name__)


def _validate_positive_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number.")
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite positive number.")


@dataclass(frozen=True)
class MeshParameters:
    """Parameters controlling OCP incremental triangulation."""

    relative_linear_deflection: float = 0.001
    min_linear_deflection: float = 1e-3
    max_linear_deflection: float = 1.0
    angular_deflection: float = 0.5
    parallel: bool = True

    def __post_init__(self) -> None:
        _validate_positive_finite(
            "relative_linear_deflection", self.relative_linear_deflection
        )
        _validate_positive_finite("min_linear_deflection", self.min_linear_deflection)
        _validate_positive_finite("max_linear_deflection", self.max_linear_deflection)
        _validate_positive_finite("angular_deflection", self.angular_deflection)
        if self.min_linear_deflection > self.max_linear_deflection:
            raise ValueError(
                "min_linear_deflection must be less than or equal to max_linear_deflection."
            )
        if not isinstance(self.parallel, bool):
            raise ValueError("parallel must be a bool.")


def compute_linear_deflection(shape: TopoDS_Shape, params: MeshParameters) -> float:
    """Compute an adaptive linear deflection from the shape's bounding box.

    Uses ``BRepBndLib.AddOptimal_s`` and ``Bnd_Box.SquareExtent()`` because
    ``Bnd_Box.Get()`` is unusable in OCP 8.0.1.1.0 (unregistered ``Limits`` type).
    """
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    try:
        box = Bnd_Box()
        BRepBndLib.AddOptimal_s(shape, box)
        if box.IsVoid():
            logger.warning(
                "STEP bounding box is void; falling back to min_linear_deflection=%s",
                params.min_linear_deflection,
            )
            return params.min_linear_deflection

        square_extent = box.SquareExtent()
    except (MemoryError, KeyboardInterrupt):
        raise
    except Exception as exc:
        raise CadParseError("Failed to compute bounding box for STEP geometry.") from exc

    if not math.isfinite(square_extent) or square_extent <= 0.0:
        logger.warning(
            "STEP bounding box is degenerate (square_extent=%s); using min_linear_deflection=%s",
            square_extent,
            params.min_linear_deflection,
        )
        return params.min_linear_deflection

    diagonal = math.sqrt(square_extent)
    raw = diagonal * params.relative_linear_deflection
    return max(params.min_linear_deflection, min(params.max_linear_deflection, raw))
