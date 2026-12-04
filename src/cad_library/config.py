"""Runtime data locations resolved independently of the working directory."""

from dataclasses import dataclass
import os
from pathlib import Path

from cad_library.core.storage.version_control.paths import local_path
from cad_library.exceptions import VersionControlError


@dataclass(frozen=True)
class LibraryConfig:
    data_root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_root", self.data_root.resolve())

    @classmethod
    def for_workspace(cls, workspace_root: Path) -> "LibraryConfig":
        return cls(workspace_root / "data")

    @property
    def staging_dir(self) -> Path:
        return self.data_root / "staging"


@dataclass(frozen=True)
class VersionControlConfig:
    """P6 data location, independently selected from the P5 model library."""

    data_root: Path

    def __post_init__(self) -> None:
        local_path(self.data_root)

    @classmethod
    def resolve(
        cls, *, data_root: Path | None = None, workspace_root: Path | None = None,
    ) -> "VersionControlConfig":
        """Use an explicit root, an environment override, or the mode default."""
        if data_root is not None:
            return cls(data_root)
        override = os.environ.get("CADMODELLIBRARY_P6_DATA_ROOT")
        if override is not None:
            return cls(Path(override))
        if workspace_root is not None:
            local_path(workspace_root)
            return cls(workspace_root / "data" / "version_control")
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise VersionControlError("INVALID_ARGUMENT", "LOCALAPPDATA is unavailable.")
        return cls(Path(local_app_data) / "CADModelLibrary" / "version_control")
