"""Shared publication and ownership-safe recovery for registration and commits."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
from threading import Event
from typing import BinaryIO
from uuid import uuid4

from cad_library.config import VersionControlConfig
from cad_library.contracts import ChangePreview, ChangeSummary, CommitRecord, SnapshotFile, TaskContext, TaskProgress
from cad_library.core.storage.version_control.hashing import check_cancelled, digest_stream
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging, StagedObject
from cad_library.core.storage.version_control.workspace import ChunkCancellation, hold_root, read_workspace
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Binding, Projects

_LOG = logging.getLogger(__name__)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _Operation:
    id: str
    repo_id: str
    commit_id: str
    expected_head: str | None = None

    @property
    def kind(self) -> str:
        return "register" if self.expected_head is None else "commit"


class VersionRegistration:
    def __init__(self, config: VersionControlConfig, database: VersionControlDatabase) -> None:
        self._database = database
        self._staging = RegistrationStaging(config.data_root)
        self._objects = ObjectStore(config)
        self._blocked = Event()

    def require_writable(self) -> None:
        if self._blocked.is_set():
            raise VersionControlError("REPOSITORY_ERROR", "版本发布状态待恢复，当前无法写入工程版本库。")

    def register(
        self, name: str, root: Path, root_handle: int, root_key: str, types: tuple[str, ...],
        extensions: frozenset[str], task: TaskContext,
    ) -> CommitRecord:
        self.require_writable()
        with self._database.connect() as db:
            if Projects(db).bound(root_key):
                raise VersionControlError("ROOT_ALREADY_BOUND", "该实际目录已经绑定到工程。")
        operation = _Operation(uuid4().hex, uuid4().hex, uuid4().hex)

        def collect(staged: dict[str, StagedObject]) -> tuple[CommitRecord, tuple[SnapshotFile, ...]]:
            def capture(relative: str, source: BinaryIO, chunk_task: TaskContext) -> tuple[str, int]:
                item = self._capture(operation, staged, source, chunk_task)
                return item.sha256, item.size_bytes

            snapshot = read_workspace(root, root_handle, extensions, task, read_file=capture)
            record = CommitRecord(
                operation.repo_id, operation.commit_id, None, 1, "初始化工程", utc_now(),
                len(snapshot), ChangeSummary(len(snapshot), 0, 0, 0),
            )
            return record, snapshot

        def write(record: CommitRecord, snapshot: tuple[SnapshotFile, ...], staged: dict[str, StagedObject]) -> None:
            self._commit(operation, record, name, root, root_key, types, snapshot)

        return self._publish(operation, task, collect, write)

    def commit_version(
        self, binding: Binding, preview: ChangePreview, expected: tuple[SnapshotFile, ...],
        message: str, extensions: frozenset[str], task: TaskContext,
    ) -> CommitRecord:
        operation = _Operation(uuid4().hex, binding.repo_id, uuid4().hex, binding.head.commit_id)
        expected_hashes = {file.relative_path: file.sha256 for file in expected}
        removals = {
            change.relative_path: change.removal_reason for change in preview.files
            if change.status == "DELETED" and change.removal_reason is not None
        }
        with self._database.connect() as db:
            registered = Projects(db).object_sizes(binding.repo_id, set(expected_hashes.values()))

        def collect(staged: dict[str, StagedObject]) -> tuple[CommitRecord, tuple[SnapshotFile, ...]]:
            def capture(relative: str, source: BinaryIO, chunk_task: TaskContext) -> tuple[str, int]:
                expected_hash = expected_hashes.get(relative)
                if expected_hash is None or expected_hash in registered or expected_hash in staged:
                    return digest_stream(source, chunk_task, source_error="SCAN_INCOMPLETE")
                item = self._capture(operation, staged, source, chunk_task)
                return item.sha256, item.size_bytes

            with hold_root(binding.root_path, binding.root_key) as (handle, _):
                snapshot = read_workspace(binding.root_path, handle, extensions, task, read_file=capture)
            if snapshot != expected:
                raise VersionControlError("STALE_PREVIEW", "工程内容与确认的预览不一致，请重新扫描。")
            summary = preview.summary
            if not (summary.added or summary.modified or summary.deleted):
                raise VersionControlError("NO_CHANGES", "没有可提交的文件变化。")
            self._verify_reused(binding.repo_id, snapshot, registered, task)
            return CommitRecord(
                binding.repo_id, operation.commit_id, binding.head.commit_id,
                binding.head.version_number + 1, message, utc_now(), len(snapshot), summary,
            ), snapshot

        def write(record: CommitRecord, snapshot: tuple[SnapshotFile, ...], staged: dict[str, StagedObject]) -> None:
            self._commit_version(operation, binding, record, snapshot, staged, removals)

        return self._publish(operation, task, collect, write)

    def _capture(
        self, operation: _Operation, staged: dict[str, StagedObject], source: BinaryIO, task: TaskContext,
    ) -> StagedObject:
        item = self._staging.stage(operation.id, source, task)
        previous = staged.setdefault(item.sha256, item)
        if previous.size_bytes != item.size_bytes:
            raise VersionControlError("REPOSITORY_CORRUPT", "相同摘要对应不同对象大小。")
        return item

    def _verify_reused(
        self, repo_id: str, snapshot: tuple[SnapshotFile, ...], registered: dict[str, int], task: TaskContext,
    ) -> None:
        sizes: dict[str, int] = {}
        for file in snapshot:
            if sizes.setdefault(file.sha256, file.size_bytes) != file.size_bytes:
                raise VersionControlError("REPOSITORY_CORRUPT", "快照内同一对象的大小不一致。")
        reuse = registered.keys() & sizes.keys()
        task.report_progress(TaskProgress("校验已有对象", 0, len(reuse), "files"))
        chunks = ChunkCancellation(task)
        for index, digest in enumerate(sorted(reuse), 1):
            check_cancelled(task)
            if registered[digest] != sizes[digest]:
                raise VersionControlError("REPOSITORY_CORRUPT", "版本库对象大小与登记不一致。")
            with self._objects.open_verified(repo_id, digest, chunks, size_bytes=sizes[digest]):
                pass
            task.report_progress(TaskProgress("校验已有对象", index, len(reuse), "files"))

    def _publish(
        self, operation: _Operation, task: TaskContext,
        collect: Callable[[dict[str, StagedObject]], tuple[CommitRecord, tuple[SnapshotFile, ...]]],
        write: Callable[[CommitRecord, tuple[SnapshotFile, ...], dict[str, StagedObject]], None],
    ) -> CommitRecord:
        check_cancelled(task)
        try:
            self._staging.create(operation.id)
        except (OSError, VersionControlError):
            _LOG.warning("P6 staging initialization failed for %s", operation.id)
            raise
        staged: dict[str, StagedObject] = {}

        prepare_attempted = False
        prepared = False
        commit_attempted = False
        try:
            record, snapshot = collect(staged)
            task.report_progress(TaskProgress("校验暂存对象", 0, len(staged), "files"))
            chunks = ChunkCancellation(task)
            for index, item in enumerate(staged.values(), 1):
                self._objects.verify_staged(item, chunks)
                task.report_progress(TaskProgress("校验暂存对象", index, len(staged), "files"))
            check_cancelled(task)
            prepare_attempted = True
            self._prepare(operation, record.created_at, staged)
            prepared = True
            phase = "发布初始版本" if operation.kind == "register" else "发布版本"
            task.report_progress(TaskProgress(phase, 0, None, "files"))
            check_cancelled(task)
            # Cancellation is closed for the whole operation, even for an empty V1.
            for item in staged.values():
                self._objects.publish_staged(operation.repo_id, item)
            commit_attempted = True
            write(record, snapshot, staged)
        except Exception:
            if not prepare_attempted:
                self._cleanup(operation)
                raise
            try:
                state = self._state(operation)
                if (prepared and state is None) or (state == "COMMITTED" and not commit_attempted):
                    raise VersionControlError("REPOSITORY_ERROR", "注册日志与发布阶段不一致。")
            except (OSError, VersionControlError) as exc:
                self._blocked.set()
                _LOG.error("Unable to resolve P6 publication %s", operation.id)
                message = "无法确认注册结果" if operation.kind == "register" else "无法确认提交结果"
                raise VersionControlError("REPOSITORY_ERROR", message + "，已保留恢复记录。") from exc
            if state == "COMMITTED":
                try:
                    self._verify_committed(operation)
                except (OSError, VersionControlError):
                    self._blocked.set()
                    raise
                self._cleanup(operation, logged=True)
                return record
            if state == "PREPARED":
                self._rollback(operation)
            else:
                self._cleanup(operation)
            raise
        self._cleanup(operation, logged=True)
        return record

    def recover(self) -> OSError | VersionControlError | None:
        """Reconcile publication logs and private directories before accepting work."""
        failure: OSError | VersionControlError | None = None
        try:
            with self._database.connect() as db:
                operations = [
                    _Operation(*row) for row in db.execute(
                        """SELECT operation_id,repo_id,target_commit_id,expected_head
                           FROM publish_operations ORDER BY operation_id""",
                    )
                ]
                logged_ids = {row[0] for row in db.execute("SELECT operation_id FROM publish_operations")}
        except VersionControlError as exc:
            self._blocked.set()
            _LOG.error("Unable to read the P6 publication log at startup.")
            return exc
        for operation in operations:
            try:
                self._staging.path_for(operation.id)
                state = self._state(operation)
                if state == "PREPARED":
                    error = self._rollback(operation)
                elif state == "COMMITTED":
                    self._verify_committed(operation)
                    error = self._cleanup(operation, logged=True)
                else:
                    raise VersionControlError("REPOSITORY_ERROR", "恢复时注册日志消失。")
                if failure is None:
                    failure = error
            except (OSError, VersionControlError) as exc:
                self._blocked.set()
                if failure is None:
                    failure = exc
                _LOG.error("P6 registration recovery retained unresolved evidence (%s)", type(exc).__name__)
        try:
            orphan_ids = set(self._staging.operation_ids()) - logged_ids
        except (OSError, VersionControlError) as exc:
            self._blocked.set()
            _LOG.error("Unable to inspect P6 private registration staging (%s)", type(exc).__name__)
            return failure if failure is not None else exc
        for operation_id in sorted(orphan_ids):
            try:
                with self._staging.hold_operation(operation_id):
                    pass
            except (OSError, VersionControlError) as exc:
                _LOG.warning("P6 unlogged staging retained for %s (%s)", operation_id, type(exc).__name__)
                continue
            try:
                self._staging.cleanup(operation_id)
            except (OSError, VersionControlError) as exc:
                _LOG.warning("P6 owned staging cleanup deferred for %s (%s)", operation_id, type(exc).__name__)
                if failure is None:
                    failure = exc
        if failure is not None:
            self._blocked.set()
        return failure

    def _verify_committed(self, operation: _Operation) -> None:
        with self._database.connect() as db:
            snapshot = Projects(db).snapshot(operation.repo_id, operation.commit_id)
        for digest, size in {file.sha256: file.size_bytes for file in snapshot}.items():
            with self._objects.open_verified(operation.repo_id, digest, size_bytes=size):
                pass

    def _prepare(self, operation: _Operation, now: str, staged: dict[str, StagedObject]) -> None:
        self.require_writable()
        with self._database.transaction() as db:
            db.execute(
                """INSERT INTO publish_operations
                   (operation_id,repo_id,operation_type,expected_head,target_commit_id,state,created_at)
                   VALUES (?,?,?,?,?,'PREPARED',?)""",
                (operation.id, operation.repo_id, operation.kind, operation.expected_head, operation.commit_id, now),
            )
            db.executemany(
                "INSERT INTO publish_new_objects(operation_id,sha256,staged_file_id) VALUES (?,?,?)",
                ((operation.id, digest, item.file_id) for digest, item in staged.items()),
            )

    def _commit(
        self, operation: _Operation, record: CommitRecord, name: str, root: Path,
        root_key: str, types: tuple[str, ...], snapshot: tuple[SnapshotFile, ...],
    ) -> None:
        with self._database.transaction() as db:
            projects = Projects(db)
            if projects.bound(root_key):
                raise VersionControlError("ROOT_ALREADY_BOUND", "该实际目录已经绑定到工程。")
            projects.create_v1(record, name, root, root_key, types, snapshot)
            self._mark_committed(db, operation)

    def _commit_version(
        self, operation: _Operation, binding: Binding, record: CommitRecord,
        snapshot: tuple[SnapshotFile, ...], staged: dict[str, StagedObject], removals: dict[str, str],
    ) -> None:
        with self._database.transaction() as db:
            Projects(db).append_version(
                binding, record, snapshot, {digest: item.size_bytes for digest, item in staged.items()}, removals,
            )
            self._mark_committed(db, operation)

    @staticmethod
    def _mark_committed(db: sqlite3.Connection, operation: _Operation) -> None:
        changed = db.execute(
            """UPDATE publish_operations SET state='COMMITTED'
               WHERE operation_id=? AND repo_id=? AND target_commit_id=?
                 AND operation_type=? AND expected_head IS ? AND state='PREPARED'""",
            (operation.id, operation.repo_id, operation.commit_id, operation.kind, operation.expected_head),
        ).rowcount
        if changed != 1:
            raise VersionControlError("REPOSITORY_ERROR", "版本发布日志状态不一致。")

    def _state(self, operation: _Operation) -> str | None:
        with self._database.connect() as db:
            return self._read_state(db, operation)

    @staticmethod
    def _read_state(db: sqlite3.Connection, operation: _Operation) -> str | None:
        row = db.execute(
            "SELECT * FROM publish_operations WHERE operation_id=?", (operation.id,),
        ).fetchone()
        project = db.execute(
            "SELECT head_commit_id FROM projects WHERE repo_id=?", (operation.repo_id,),
        ).fetchone()

        def commit(commit_id: str) -> sqlite3.Row | None:
            return db.execute(
                "SELECT parent_commit_id,version_number FROM commits WHERE repo_id=? AND commit_id=?",
                (operation.repo_id, commit_id),
            ).fetchone()

        target = commit(operation.commit_id)
        expected = operation.expected_head
        head = project[0] if project is not None else None
        old_state = (
            project is None if expected is None else head == expected and commit(expected) is not None
        )
        if row is None and old_state and target is None:
            return None
        if row is not None and (
            row["repo_id"], row["target_commit_id"], row["operation_type"], row["expected_head"]
        ) == (operation.repo_id, operation.commit_id, operation.kind, expected):
            if row["state"] == "PREPARED" and old_state and target is None:
                return "PREPARED"
            if row["state"] == "COMMITTED" and target is not None and target[0] == expected:
                visited: set[str] = set()
                number: int | None = None
                while head is not None and head not in visited:
                    node = commit(head)
                    if node is None or (number is not None and node[1] != number):
                        break
                    visited.add(head)
                    parent, version = node
                    if parent is None:
                        if version == 1 and operation.commit_id in visited:
                            return "COMMITTED"
                        break
                    head, number = parent, version - 1
        raise VersionControlError("REPOSITORY_ERROR", "注册发布状态互相矛盾。" if expected is None
                                  else "版本发布状态互相矛盾。")

    def _cleanup(self, operation: _Operation, *, logged: bool = False) -> OSError | VersionControlError | None:
        try:
            self._staging.cleanup(operation.id)
            if logged:
                with self._database.transaction() as db:
                    db.execute("DELETE FROM publish_new_objects WHERE operation_id=?", (operation.id,))
                    db.execute("DELETE FROM publish_operations WHERE operation_id=?", (operation.id,))
        except (OSError, VersionControlError) as exc:
            _LOG.warning("P6 registration cleanup deferred for %s (%s)", operation.id, type(exc).__name__)
            return exc
        return None

    def _rollback(self, operation: _Operation) -> OSError | VersionControlError | None:
        try:
            with self._database.transaction() as db:
                if self._read_state(db, operation) != "PREPARED":
                    raise VersionControlError("REPOSITORY_ERROR", "无法确认补偿操作的发布前状态。")
                planned = db.execute(
                    "SELECT sha256,staged_file_id FROM publish_new_objects WHERE operation_id=?",
                    (operation.id,),
                ).fetchall()
                for digest, staged_id in planned:
                    def referenced() -> bool:
                        return db.execute(
                            "SELECT 1 FROM snapshot_files WHERE repo_id=? AND sha256=? LIMIT 1",
                            (operation.repo_id, digest),
                        ).fetchone() is not None

                    self._objects.compensate(operation.repo_id, digest, staged_id, is_referenced=referenced)
        except (OSError, VersionControlError) as exc:
            self._blocked.set()
            _LOG.warning("P6 registration compensation deferred for %s (%s)", operation.id, type(exc).__name__)
            return exc
        return self._cleanup(operation, logged=True)
