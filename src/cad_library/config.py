"""Runtime data locations resolved independently of the working directory."""

from dataclasses import dataclass
from pathlib import Path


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
