"""Synchronous P6.2 backend backed by an exclusively opened data root."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from threading import Condition
from typing import cast

from cad_library.config import VersionControlConfig
from cad_library.contracts import (
    CommitDetail, CommitRecord, FileChange, FileType, ProjectRecord, RemovalReason,
    SnapshotFile, TaskContext, WorkspaceStatus,
)
from cad_library.core.storage.version_control.hashing import check_cancelled
from cad_library.core.storage.version_control.paths import require_separate_workspace
from cad_library.core.storage.version_control.workspace import hold_root
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Binding, Projects
from cad_library.services.version_registration import VersionRegistration

_FILE_TYPES = (
    FileType("step", "STEP", (".step", ".stp"), True),
    FileType("stl", "STL", (".stl",), True),
)


def _type_ids(values: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or not values or any(
        not isinstance(value, str) or value not in {item.id for item in _FILE_TYPES}
        for value in values
    ) or len(set(values)) != len(values):
        raise VersionControlError("INVALID_ARGUMENT", "请选择至少一种有效且互不重复的文件类型。")
    return tuple(sorted(values))


def _extensions(types: tuple[str, ...]) -> frozenset[str]:
    return frozenset(extension for item in _FILE_TYPES if item.id in types for extension in item.extensions)


class VersionControlService:
    """Use one service per active database lifetime. Drain workers before closing it."""

    def __init__(self, config: VersionControlConfig, database: VersionControlDatabase) -> None:
        if database.path.parent != config.data_root:
            raise ValueError("Service and database must use the same data root.")
        self._config = config
        self._database = database
        self._registration = VersionRegistration(config, database)
        self._registration_slot = Condition()
        self._registering: set[str] = set()
        self._registration.recover()

    @classmethod
    @contextmanager
    def open(cls, config: VersionControlConfig) -> Iterator["VersionControlService"]:
        database = VersionControlDatabase(config)
        with database.lifetime():
            yield cls(config, database)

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

    def list_projects(self) -> list[ProjectRecord]:
        with self._database.connect() as db:
            bindings = Projects(db).bindings()
        return [self._project(binding) for binding in bindings]

    def get_project(self, repo_id: str) -> ProjectRecord:
        with self._database.connect() as db:
            binding = Projects(db).binding(repo_id)
        return self._project(binding)

    def get_history(self, repo_id: str) -> list[CommitRecord]:
        with self._database.connect() as db:
            return Projects(db).history(repo_id)

    def get_snapshot_files(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]:
        with self._database.connect() as db:
            projects = Projects(db)
            projects.binding(repo_id)
            return projects.snapshot(repo_id, commit_id)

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
