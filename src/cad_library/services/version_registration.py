"""Operation-level V1 publication and ownership-safe failure settlement."""

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
from threading import Event
from typing import BinaryIO
from uuid import uuid4

from cad_library.config import VersionControlConfig
from cad_library.contracts import ChangeSummary, CommitRecord, SnapshotFile, TaskContext, TaskProgress
from cad_library.core.storage.version_control.hashing import check_cancelled
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging, StagedObject
from cad_library.core.storage.version_control.workspace import read_workspace
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Projects

_LOG = logging.getLogger(__name__)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _Operation:
    id: str
    repo_id: str
    commit_id: str


class VersionRegistration:
    def __init__(self, config: VersionControlConfig, database: VersionControlDatabase) -> None:
        self._database = database
        self._staging = RegistrationStaging(config.data_root)
        self._objects = ObjectStore(config)
        self._blocked = Event()

    def require_writable(self) -> None:
        if self._blocked.is_set():
            raise VersionControlError("REPOSITORY_ERROR", "注册状态待恢复，当前无法写入工程版本库。")

    def register(
        self, name: str, root: Path, root_handle: int, root_key: str, types: tuple[str, ...],
        extensions: frozenset[str], task: TaskContext,
    ) -> CommitRecord:
        self.require_writable()
        with self._database.connect() as db:
            if Projects(db).bound(root_key):
                raise VersionControlError("ROOT_ALREADY_BOUND", "该实际目录已经绑定到工程。")
        check_cancelled(task)
        operation = _Operation(uuid4().hex, uuid4().hex, uuid4().hex)
        try:
            self._staging.create(operation.id)
        except (OSError, VersionControlError):
            _LOG.warning("P6 staging initialization failed for %s", operation.id)
            raise
        staged: dict[str, StagedObject] = {}

        def capture(source: BinaryIO, chunk_task: TaskContext) -> tuple[str, int]:
            item = self._staging.stage(operation.id, source, chunk_task)
            previous = staged.setdefault(item.sha256, item)
            if previous.size_bytes != item.size_bytes:
                raise VersionControlError("REPOSITORY_CORRUPT", "相同摘要对应不同对象大小。")
            return item.sha256, item.size_bytes

        prepare_attempted = False
        prepared = False
        commit_attempted = False
        try:
            snapshot = read_workspace(root, root_handle, extensions, task, read_file=capture)
            record = CommitRecord(
                operation.repo_id, operation.commit_id, None, 1, "初始化工程", utc_now(),
                len(snapshot), ChangeSummary(len(snapshot), 0, 0, 0),
            )
            prepare_attempted = True
            self._prepare(operation, record.created_at, staged)
            prepared = True
            task.report_progress(TaskProgress("发布初始版本", 0, None, "files"))
            check_cancelled(task)
            # Cancellation is closed for the whole operation, even for an empty V1.
            for item in staged.values():
                self._objects.publish_staged(operation.repo_id, item)
            commit_attempted = True
            self._commit(operation, record, name, root, root_key, types, snapshot)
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
                _LOG.error("Unable to resolve P6 registration %s", operation.id)
                raise VersionControlError("REPOSITORY_ERROR", "无法确认注册结果，已保留恢复记录。") from exc
            if state == "COMMITTED":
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
        """Reconcile registration logs and private directories before accepting work."""
        failure: OSError | VersionControlError | None = None
        try:
            with self._database.connect() as db:
                operations = [
                    _Operation(*row) for row in db.execute(
                        """SELECT operation_id,repo_id,target_commit_id
                           FROM publish_operations WHERE operation_type='register' ORDER BY operation_id""",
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
                   VALUES (?,?,'register',NULL,?,'PREPARED',?)""",
                (operation.id, operation.repo_id, operation.commit_id, now),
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
            changed = db.execute(
                """UPDATE publish_operations SET state='COMMITTED'
                   WHERE operation_id=? AND repo_id=? AND target_commit_id=?
                     AND operation_type='register' AND expected_head IS NULL AND state='PREPARED'""",
                (operation.id, operation.repo_id, operation.commit_id),
            ).rowcount
            if changed != 1:
                raise VersionControlError("REPOSITORY_ERROR", "注册发布日志状态不一致。")

    def _state(self, operation: _Operation) -> str | None:
        with self._database.connect() as db:
            row = db.execute(
                "SELECT * FROM publish_operations WHERE operation_id=?", (operation.id,),
            ).fetchone()
            project = db.execute(
                "SELECT head_commit_id FROM projects WHERE repo_id=?", (operation.repo_id,),
            ).fetchone()
            commit = db.execute(
                "SELECT version_number FROM commits WHERE repo_id=? AND commit_id=?",
                (operation.repo_id, operation.commit_id),
            ).fetchone()
        if row is None and project is None and commit is None:
            return None
        if row is not None and (
            row["repo_id"], row["target_commit_id"], row["operation_type"], row["expected_head"]
        ) == (operation.repo_id, operation.commit_id, "register", None):
            if row["state"] == "PREPARED" and project is None and commit is None:
                return "PREPARED"
            if (
                row["state"] == "COMMITTED" and project is not None and commit is not None
                and project[0] == operation.commit_id and commit[0] == 1
            ):
                return "COMMITTED"
        raise VersionControlError("REPOSITORY_ERROR", "注册发布状态互相矛盾。")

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
