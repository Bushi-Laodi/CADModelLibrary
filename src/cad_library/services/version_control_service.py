"""Synchronous version control backed by an exclusively opened data root."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from _thread import LockType
from threading import Condition, Lock
from typing import Literal, ParamSpec, TypeVar, cast
from uuid import uuid4

from cad_library.config import VersionControlConfig
from cad_library.contracts import (
    ChangePreview, ChangeSummary, CommitDetail, CommitRecord, ExportResult, FileChange, FileType,
    PreviewSource, ProjectRecord, RemovalReason, SnapshotFile, TaskContext, TaskProgress, VerifyReport, WorkspaceStatus,
)
from cad_library.core.storage.version_control.exporter import export_snapshot
from cad_library.core.storage.version_control.hashing import check_cancelled
from cad_library.core.storage.version_control.integrity import verify_history
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import relative_path as checked_relative_path, require_separate_workspace
from cad_library.core.storage.version_control.preview_store import PreviewStore
from cad_library.core.storage.version_control.workspace import hold_root, read_workspace
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Binding, Projects
from cad_library.services.version_registration import VersionRegistration, utc_now

_FILE_TYPES = (
    FileType("step", "STEP", (".step", ".stp"), True),
    FileType("stl", "STL", (".stl",), True),
)
_TYPE_IDS = frozenset(item.id for item in _FILE_TYPES)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _display_errors(method: Callable[_P, _R]) -> Callable[_P, _R]:
    """Translate legacy storage errors at the service boundary, retaining their cause."""
    messages = {
        "UNSAFE_PATH": "路径不安全，请检查工程目录、链接或文件名称。",
        "STORAGE_ERROR": "无法读写应用的暂存目录或对象存储。",
        "REPOSITORY_ERROR": "工程版本库操作失败，请检查后重试。",
        "REPOSITORY_CORRUPT": "工程版本库中的记录或对象不一致。",
        "REPOSITORY_BUSY": "工程版本库正忙，请稍后重试。",
        "CANCELLED": "操作已取消。",
    }

    @wraps(method)
    def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return method(*args, **kwargs)
        except VersionControlError as exc:
            if exc.code not in messages or any("\u4e00" <= char <= "\u9fff" for char in exc.message):
                raise
            raise VersionControlError(exc.code, messages[exc.code]) from exc

    return invoke


@dataclass(frozen=True)
class _PreviewBasis:
    binding: Binding
    preview: ChangePreview
    snapshot: tuple[SnapshotFile, ...]
    candidate_key: str | None = None


@dataclass
class _RepositoryWork:
    guard: LockType = field(default_factory=Lock)
    configuration: LockType = field(default_factory=Lock)
    active: set[str] = field(default_factory=set)
    preview: _PreviewBasis | None = None

    @contextmanager
    def occupy(self, operation: Literal["scan", "configuration", "commit", "rebind"]) -> Iterator[None]:
        exclusive = {"commit", "rebind"}
        with self.guard:
            if operation in self.active or exclusive & self.active or (operation in exclusive and self.active):
                raise VersionControlError("REPOSITORY_BUSY", "该工程已有冲突任务，请稍后重试。")
            self.active.add(operation)
        try:
            yield
        finally:
            with self.guard:
                self.active.remove(operation)


def _type_ids(values: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or not values or any(
        not isinstance(value, str) or value not in _TYPE_IDS
        for value in values
    ) or len(set(values)) != len(values):
        raise VersionControlError("INVALID_ARGUMENT", "请选择至少一种有效且互不重复的文件类型。")
    return tuple(sorted(values))


def _extensions(types: tuple[str, ...]) -> frozenset[str]:
    return frozenset(extension for item in _FILE_TYPES if item.id in types for extension in item.extensions)


def _changes(
    base: tuple[SnapshotFile, ...], current: tuple[SnapshotFile, ...], enabled: frozenset[str],
    task: TaskContext,
) -> tuple[ChangeSummary, tuple[FileChange, ...]]:
    before = {file.relative_path: file for file in base}
    after = {file.relative_path: file for file in current}
    files: list[FileChange] = []
    counts = dict.fromkeys(("ADDED", "MODIFIED", "DELETED", "UNCHANGED"), 0)
    for path in sorted(before.keys() | after.keys()):
        check_cancelled(task)
        old, new = before.get(path), after.get(path)
        if old is None:
            change = FileChange(path, "ADDED", None, new, None)
        elif new is None:
            reason: RemovalReason = (
                "MISSING_FROM_WORKSPACE" if Path(path).suffix.lower() in enabled else "TRACKING_DISABLED"
            )
            change = FileChange(path, "DELETED", old, None, reason)
        elif old.sha256 != new.sha256:
            change = FileChange(path, "MODIFIED", old, new, None)
        else:
            change = FileChange(path, "UNCHANGED", old, new, None)
        files.append(change)
        counts[change.status] += 1
    return ChangeSummary(counts["ADDED"], counts["MODIFIED"], counts["DELETED"], counts["UNCHANGED"]), tuple(files)


class VersionControlService:
    """Use one service per active database lifetime. Drain workers before closing it."""

    def __init__(self, config: VersionControlConfig, database: VersionControlDatabase) -> None:
        if database.path.parent != config.data_root:
            raise ValueError("Service and database must use the same data root.")
        self._config = config
        self._database = database
        self._registration = VersionRegistration(config, database)
        self._previews = PreviewStore(config)
        self._registration_slot = Condition()
        self._registering: set[str] = set()
        self._repo_guard = Lock()
        self._repository_work: dict[str, _RepositoryWork] = {}
        self._recovery_failure = self._registration.recover()

    @classmethod
    @contextmanager
    def open(
        cls, config: VersionControlConfig, *, require_recovered: bool = False,
    ) -> Iterator["VersionControlService"]:
        """Open under the instance lock. Desktop startup requires successful recovery."""
        database = VersionControlDatabase(config)
        with database.lifetime():
            service = cls(config, database)
            if require_recovered and service._recovery_failure is not None:
                failure = service._recovery_failure
                if isinstance(failure, VersionControlError):
                    raise failure
                raise VersionControlError("STORAGE_ERROR", "无法完成工程版本库的恢复清理。") from failure
            service._previews.recover()
            try:
                yield service
            finally:
                service._previews.close()

    @contextmanager
    def _root_slot(self, key: str, task: TaskContext) -> Iterator[None]:
        with self._registration_slot:
            while key in self._registering:
                check_cancelled(task)
                self._registration_slot.wait(timeout=0.1)
            self._registering.add(key)
        try:
            yield
        finally:
            with self._registration_slot:
                self._registering.remove(key)
                self._registration_slot.notify_all()

    @_display_errors
    def register_project(
        self, name: str, root_path: Path, file_type_ids: Sequence[str], task: TaskContext,
    ) -> CommitRecord:
        if not isinstance(name, str) or not name.strip() or not isinstance(root_path, Path) or "\0" in name:
            raise VersionControlError("INVALID_ARGUMENT", "请输入有效的工程名称和目录。")
        types = _type_ids(file_type_ids)
        check_cancelled(task)
        with hold_root(root_path) as (handle, key), self._root_slot(key, task):
            require_separate_workspace(root_path, self._config.data_root)
            return self._registration.register(name.strip(), root_path, handle, key, types, _extensions(types), task)

    def list_file_types(self) -> tuple[FileType, ...]:
        return _FILE_TYPES

    def _work(self, repo_id: str) -> _RepositoryWork:
        with self._repo_guard:
            if repo_id not in self._repository_work:
                self._repository_work[repo_id] = _RepositoryWork()
            return self._repository_work[repo_id]

    @_display_errors
    def update_file_types(self, repo_id: str, file_type_ids: Sequence[str]) -> ProjectRecord:
        types = _type_ids(file_type_ids)
        work = self._work(repo_id)
        with work.occupy("configuration"), work.configuration:
            with self._database.connect() as db:
                binding = Projects(db).binding(repo_id)
            if types != binding.types:
                self._registration.require_writable()
                with self._database.transaction() as db:
                    projects = Projects(db)
                    projects.update_file_types(binding, types, utc_now())
                    binding = projects.binding(repo_id)
                work.preview = None
        return self._project(binding)

    @_display_errors
    def scan_changes(self, repo_id: str, task: TaskContext) -> ChangePreview:
        return self._scan_preview(repo_id, task)

    def _scan_preview(
        self, repo_id: str, task: TaskContext, candidate: Path | None = None,
    ) -> ChangePreview:
        work = self._work(repo_id)
        with work.occupy("scan"):
            check_cancelled(task)
            with self._database.connect() as db:
                projects = Projects(db)
                binding = projects.binding(repo_id)
                base = projects.snapshot(repo_id, binding.head.commit_id)
            enabled = _extensions(binding.types)
            root = binding.root_path if candidate is None else candidate
            expected_key = binding.root_key if candidate is None else None
            with hold_root(root, expected_key) as (handle, root_key):
                if candidate is not None:
                    self._validate_candidate(binding, candidate, root_key)
                current = read_workspace(root, handle, enabled, task)
                summary, files = _changes(base, current, enabled, task)
                with work.configuration:
                    with self._database.connect() as db:
                        projects = Projects(db)
                        latest = projects.binding(repo_id)
                        if candidate is not None and projects.bound(root_key, excluding=repo_id):
                            raise VersionControlError("ROOT_ALREADY_BOUND", "该目录已绑定其他工程。")
                    if latest != binding:
                        raise VersionControlError("SCAN_INCOMPLETE", "工程绑定、版本或文件类型已变化，请重新扫描。")
                    check_cancelled(task)
                    preview = ChangePreview(
                        repo_id, binding.head.commit_id, root,
                        "commit" if candidate is None else "rebind", uuid4().hex, summary, files,
                    )
                    work.preview = _PreviewBasis(binding, preview, current, None if candidate is None else root_key)
                    return preview

    @staticmethod
    def _project(binding: Binding) -> ProjectRecord:
        status: WorkspaceStatus = "AVAILABLE"
        try:
            with hold_root(binding.root_path, binding.root_key):
                pass
        except VersionControlError:
            status = "UNAVAILABLE"
        head = binding.head
        return ProjectRecord(
            binding.repo_id, binding.name, binding.root_path, status, binding.types,
            head.commit_id, head.version_number, head.file_count, binding.created_at, head.created_at,
        )

    @_display_errors
    def list_projects(self) -> list[ProjectRecord]:
        with self._database.connect() as db:
            bindings = Projects(db).bindings()
        return [self._project(binding) for binding in bindings]

    @_display_errors
    def get_project(self, repo_id: str) -> ProjectRecord:
        with self._database.connect() as db:
            binding = Projects(db).binding(repo_id)
        return self._project(binding)

    @_display_errors
    def get_history(self, repo_id: str) -> list[CommitRecord]:
        with self._database.connect() as db:
            return Projects(db).history(repo_id)

    @_display_errors
    def get_snapshot_files(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]:
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            return projects.snapshot(repo_id, commit_id)

    @_display_errors
    def get_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail:
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            commit = projects.commit(repo_id, commit_id)
            before = {
                file.relative_path: file for file in projects.snapshot(repo_id, commit.parent_commit_id)
            } if commit.parent_commit_id is not None else {}
            after = {file.relative_path: file for file in projects.snapshot(repo_id, commit_id)}
            removals = projects.removals(repo_id, commit_id)
        changes: list[FileChange] = []
        for path in sorted(before.keys() | after.keys()):
            old, new = before.get(path), after.get(path)
            if old is None:
                changes.append(FileChange(path, "ADDED", None, new, None))
            elif new is None:
                reason = cast(RemovalReason | None, removals.get(path))
                changes.append(FileChange(path, "DELETED", old, None, reason))
            elif old.sha256 != new.sha256:
                changes.append(FileChange(path, "MODIFIED", old, new, None))
        return CommitDetail(commit, tuple(changes))

    @_display_errors
    def commit(self, repo_id: str, preview_token: str, message: str, task: TaskContext) -> CommitRecord:
        if (
            not isinstance(repo_id, str) or not repo_id.strip() or "\0" in repo_id
            or not isinstance(preview_token, str) or not preview_token or "\0" in preview_token
            or not isinstance(message, str) or not message.strip() or "\0" in message
        ):
            raise VersionControlError("INVALID_ARGUMENT", "请输入有效的提交备注和扫描令牌。")
        self._registration.require_writable()
        work = self._work(repo_id)
        with work.occupy("commit"):
            with self._database.connect() as db:
                binding = Projects(db).binding(repo_id)
                with work.guard:
                    basis = work.preview
                    if (
                        basis is None or basis.preview.token != preview_token
                        or basis.preview.repo_id != repo_id or basis.preview.kind != "commit"
                        or basis.binding != binding
                    ):
                        raise VersionControlError("STALE_PREVIEW", "扫描预览已过期，请重新扫描。")
                    work.preview = None
            return self._registration.commit_version(
                binding, basis.preview, basis.snapshot, message.strip(), _extensions(binding.types), task,
            )

    def _validate_candidate(self, binding: Binding, candidate: Path, root_key: str) -> None:
        require_separate_workspace(candidate, self._config.data_root)
        if root_key == binding.root_key and self._project(binding).workspace_status == "AVAILABLE":
            raise VersionControlError("INVALID_ARGUMENT", "候选目录与当前绑定是同一实际目录。")

    @_display_errors
    def preview_rebind(self, repo_id: str, new_root_path: Path, task: TaskContext) -> ChangePreview:
        if not isinstance(new_root_path, Path):
            raise VersionControlError("INVALID_ARGUMENT", "请选择候选工程目录。")
        return self._scan_preview(repo_id, task, new_root_path)

    @_display_errors
    def confirm_rebind(self, repo_id: str, preview_token: str, task: TaskContext) -> ProjectRecord:
        self._registration.require_writable()
        work = self._work(repo_id)
        with work.occupy("rebind"):
            check_cancelled(task)
            with self._database.connect() as db:
                binding = Projects(db).binding(repo_id)
                basis = work.preview
                if (
                    basis is None or basis.preview.token != preview_token
                    or basis.preview.kind != "rebind" or basis.binding != binding
                    or basis.candidate_key is None
                ):
                    raise VersionControlError("STALE_PREVIEW", "重新绑定预览已过期，请重新扫描。")
            work.preview = None
            candidate = basis.preview.root_path
            with hold_root(candidate) as (handle, root_key):
                if root_key != basis.candidate_key:
                    raise VersionControlError("STALE_PREVIEW", "候选目录的身份已变化，请重新预览。")
                self._validate_candidate(binding, candidate, root_key)
                current = read_workspace(candidate, handle, _extensions(binding.types), task)
                if current != basis.snapshot:
                    raise VersionControlError("STALE_PREVIEW", "候选目录的文件已变化，请重新预览。")
                task.report_progress(TaskProgress("更新工程绑定", 0, None, "files"))
                check_cancelled(task)
                with self._database.transaction() as db:
                    updated = Projects(db).rebind(binding, candidate, root_key, utc_now())
            return self._project(updated)

    @_display_errors
    def prepare_preview(self, repo_id: str, commit_id: str, relative_path: str, task: TaskContext) -> PreviewSource:
        if not isinstance(relative_path, str):
            raise VersionControlError("INVALID_ARGUMENT", "请选择历史快照中的文件。")
        checked_relative_path(relative_path)
        check_cancelled(task)
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            entry = next(
                (file for file in projects.snapshot(repo_id, commit_id) if file.relative_path == relative_path), None,
            )
        if entry is None:
            raise VersionControlError("SNAPSHOT_FILE_NOT_FOUND", "该版本中没有指定文件。")
        return self._previews.prepare(repo_id, commit_id, entry, task)

    @_display_errors
    def release_preview(self, preview_id: str) -> None:
        self._previews.release(preview_id)

    @_display_errors
    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str, task: TaskContext,
    ) -> tuple[FileChange, ...]:
        if any(
            not isinstance(value, str) or not value.strip() or "\0" in value
            for value in (repo_id, base_commit_id, target_commit_id)
        ) or base_commit_id == target_commit_id:
            raise VersionControlError("INVALID_ARGUMENT", "请选择同一工程的两个不同历史版本。")

        check_cancelled(task)
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            check_cancelled(task)
            base = projects.snapshot(repo_id, base_commit_id)
            check_cancelled(task)
            target = projects.snapshot(repo_id, target_commit_id)
        check_cancelled(task)

        before = {file.relative_path: file for file in base}
        after = {file.relative_path: file for file in target}
        changes: list[FileChange] = []
        for path in sorted(before.keys() | after.keys()):
            check_cancelled(task)
            old, new = before.get(path), after.get(path)
            if old is None:
                changes.append(FileChange(path, "ADDED", None, new, None))
            elif new is None:
                changes.append(FileChange(path, "DELETED", old, None, None))
            elif old.sha256 != new.sha256:
                changes.append(FileChange(path, "MODIFIED", old, new, None))
        check_cancelled(task)
        return tuple(changes)

    @_display_errors
    def export_version(self, repo_id: str, commit_id: str, target_dir: Path, task: TaskContext) -> ExportResult:
        check_cancelled(task)
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            snapshot = projects.snapshot(repo_id, commit_id)
            bound_roots = projects.bound_roots()
        return export_snapshot(self._config, repo_id, snapshot, bound_roots, target_dir, task)

    def export_files(
        self, repo_id: str, commit_id: str, relative_paths: Sequence[str], target_dir: Path, task: TaskContext,
    ) -> ExportResult:
        raise NotImplementedError("P6.2 尚未开放历史文件导出。")

    @_display_errors
    def verify_repository(self, repo_id: str, task: TaskContext) -> VerifyReport:
        check_cancelled(task)
        with self._database.connect() as db:
            head, commits, references = Projects(db).inspection(repo_id)
        check_cancelled(task)
        return verify_history(ObjectStore(self._config), repo_id, head, commits, references, task)
