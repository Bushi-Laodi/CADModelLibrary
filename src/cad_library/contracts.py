"""Frozen data and service interfaces shared by the backend and frontend."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

ModelFormat = Literal['step', 'stl']


@dataclass(frozen=True)
class ModelRecord:
    id: int
    name: str
    format: ModelFormat
    file_path: str
    thumbnail_path: str | None
    description: str
    category_id: int | None
    tags: tuple[str, ...]
    sha256: str
    size_bytes: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Category:
    id: int
    name: str


@dataclass(frozen=True)
class ModelMetadata:
    name: str
    description: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchQuery:
    keyword: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()
    format: ModelFormat | None = None


class ModelServicePort(Protocol):
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord: ...
    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]: ...
    def get_model(self, model_id: int) -> ModelRecord: ...
    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord: ...
    def delete_model(self, model_id: int) -> None: ...
    def resolve_model_path(self, model_id: int) -> Path: ...
    def resolve_thumbnail_path(self, model_id: int) -> Path | None: ...
    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord: ...
    def export_model(self, model_id: int, destination: Path) -> Path: ...
    def list_categories(self) -> list[Category]: ...
    def create_category(self, name: str) -> Category: ...
    def rename_category(self, category_id: int, name: str) -> Category: ...
    def delete_category(self, category_id: int) -> None: ...
    def list_tags(self) -> list[str]: ...


class CadLoaderPort(Protocol):
    def validate(self, source: Path) -> None: ...


# P6 project version control.
WorkspaceStatus = Literal['AVAILABLE', 'UNAVAILABLE']
ChangeStatus = Literal['ADDED', 'MODIFIED', 'DELETED', 'UNCHANGED']
RemovalReason = Literal['MISSING_FROM_WORKSPACE', 'TRACKING_DISABLED']


@dataclass(frozen=True)
class FileType:
    """A preset tracked file type."""

    id: str
    label: str
    extensions: tuple[str, ...]
    enabled_by_default: bool


@dataclass(frozen=True)
class ProjectRecord:
    """A project binding, current workspace availability, and HEAD metadata."""

    repo_id: str
    name: str
    root_path: Path
    workspace_status: WorkspaceStatus
    file_type_ids: tuple[str, ...]
    head_commit_id: str
    version_number: int
    file_count: int
    created_at: str
    last_commit_at: str


@dataclass(frozen=True)
class ChangeSummary:
    """File counts by change status."""

    added: int
    modified: int
    deleted: int
    unchanged: int


@dataclass(frozen=True)
class CommitRecord:
    """A published version and its change counts."""

    repo_id: str
    commit_id: str
    parent_commit_id: str | None
    version_number: int
    message: str
    created_at: str
    file_count: int
    changes: ChangeSummary


@dataclass(frozen=True)
class SnapshotFile:
    """A file in a snapshot, identified by a POSIX relative path."""

    relative_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class FileChange:
    """A file comparison with optional snapshots and removal reason."""

    relative_path: str
    status: ChangeStatus
    before: SnapshotFile | None
    after: SnapshotFile | None
    removal_reason: RemovalReason | None


@dataclass(frozen=True)
class CommitDetail:
    """The added, modified, and deleted files relative to a commit's parent."""

    commit: CommitRecord
    file_changes: tuple[FileChange, ...]


@dataclass(frozen=True)
class PreviewSource:
    """A temporary CAD preview file and the commit that supplied it."""

    preview_id: str
    repo_id: str
    commit_id: str
    relative_path: str
    local_path: Path


@dataclass(frozen=True)
class ChangePreview:
    """A complete comparison and its commit or rebind confirmation token."""

    repo_id: str
    base_commit_id: str
    root_path: Path
    kind: Literal['commit', 'rebind']
    token: str
    summary: ChangeSummary
    files: tuple[FileChange, ...]


@dataclass(frozen=True)
class ExportResult:
    """The destination and counts for a verified, published export."""

    target_dir: Path
    file_count: int
    bytes_written: int


@dataclass(frozen=True)
class VerificationIssue:
    """An integrity finding with any applicable object or snapshot identity."""

    code: str
    message: str
    commit_id: str | None
    relative_path: str | None
    object_hash: str | None


@dataclass(frozen=True)
class VerifyReport:
    """Integrity findings from a completed repository check."""

    repo_id: str
    issues: tuple[VerificationIssue, ...]


@dataclass(frozen=True)
class TaskProgress:
    """Progress within one phase, with None for an unknown total."""

    phase: str
    completed: int
    total: int | None
    unit: Literal['files', 'bytes']


class TaskContext(Protocol):
    """Cancellation and progress callbacks callable from a worker thread."""

    def is_cancelled(self) -> bool: ...
    def report_progress(self, progress: TaskProgress) -> None: ...


class VersionControlPort(Protocol):
    """Synchronous project version control; run slow operations off the GUI thread."""

    def list_projects(self) -> list[ProjectRecord]: ...
    def get_project(self, repo_id: str) -> ProjectRecord: ...
    def list_file_types(self) -> tuple[FileType, ...]: ...
    def register_project(
        self, name: str, root_path: Path, file_type_ids: Sequence[str], task: TaskContext,
    ) -> CommitRecord: ...
    def update_file_types(self, repo_id: str, file_type_ids: Sequence[str]) -> ProjectRecord: ...
    def scan_changes(self, repo_id: str, task: TaskContext) -> ChangePreview: ...
    def commit(
        self, repo_id: str, preview_token: str, message: str, task: TaskContext,
    ) -> CommitRecord: ...
    def preview_rebind(self, repo_id: str, new_root_path: Path, task: TaskContext) -> ChangePreview: ...
    def confirm_rebind(self, repo_id: str, preview_token: str, task: TaskContext) -> ProjectRecord: ...
    def get_history(self, repo_id: str) -> list[CommitRecord]: ...
    def get_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail: ...
    def get_snapshot_files(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]: ...
    def prepare_preview(
        self, repo_id: str, commit_id: str, relative_path: str, task: TaskContext,
    ) -> PreviewSource: ...
    def release_preview(self, preview_id: str) -> None: ...
    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str, task: TaskContext,
    ) -> tuple[FileChange, ...]: ...
    def export_version(
        self, repo_id: str, commit_id: str, target_dir: Path, task: TaskContext,
    ) -> ExportResult: ...
    def export_files(
        self, repo_id: str, commit_id: str, relative_paths: Sequence[str], target_dir: Path, task: TaskContext,
    ) -> ExportResult: ...
    def verify_repository(self, repo_id: str, task: TaskContext) -> VerifyReport: ...
