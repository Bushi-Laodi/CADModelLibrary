"""NTFS integration coverage for linear commits and publication recovery."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from uuid import uuid4

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import TaskProgress
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import object_relative_path
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Projects
from cad_library.services.version_control_service import VersionControlService
from cad_library.services.version_registration import VersionRegistration

pytestmark = pytest.mark.skipif(os.name != "nt", reason="P6.3 requires Windows NTFS")


class Task:
    def __init__(self, callback: Callable[[TaskProgress], None] | None = None) -> None:
        self.callback = callback
        self.cancelled = False

    def is_cancelled(self) -> bool:
        return self.cancelled

    def report_progress(self, progress: TaskProgress) -> None:
        if self.callback is not None:
            self.callback(progress)


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[VersionControlConfig, Path]:
    root = tmp_path / "engineering"
    root.mkdir()
    return VersionControlConfig(tmp_path / "library"), root


def test_three_versions_preserve_history_and_record_removal_reasons(workspace) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"original")
    (root / "gone.step").write_bytes(b"removed")
    (root / "mesh.stl").write_bytes(b"retained until disabled")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("project", root, ("step", "stl"), Task())
        repo = v1.repo_id
        original = service.get_snapshot_files(repo, v1.commit_id)
        (root / "part.step").write_bytes(b"revised")
        (root / "gone.step").unlink()
        (root / "new.STP").write_bytes(b"revised")
        preview = service.scan_changes(repo, Task())
        v2 = service.commit(repo, preview.token, "  revised  ", Task())
        assert v2.message == "revised" and v2.parent_commit_id == v1.commit_id
        assert (v2.changes.added, v2.changes.modified, v2.changes.deleted, v2.changes.unchanged) == (1, 1, 1, 1)
        assert {c.relative_path: c.removal_reason for c in service.get_commit_detail(repo, v2.commit_id).file_changes}[
            "gone.step"
        ] == "MISSING_FROM_WORKSPACE"
        service.update_file_types(repo, ("step",))
        v3 = service.commit(repo, service.scan_changes(repo, Task()).token, "disable mesh", Task())
        assert v3.parent_commit_id == v2.commit_id and v3.version_number == 3
        assert service.get_commit_detail(repo, v3.commit_id).file_changes[0].removal_reason == "TRACKING_DISABLED"
        assert (root / "mesh.stl").exists()
    root.rename(root.with_name("offline"))
    with VersionControlService.open(config, require_recovered=True) as service:
        assert service.get_project(repo).workspace_status == "UNAVAILABLE"
        assert service.get_history(repo) == [v3, v2, v1]
        assert service.get_snapshot_files(repo, v1.commit_id) == original
        for commit, payload in ((v1, b"original"), (v2, b"revised"), (v3, b"revised")):
            snapshot = service.get_snapshot_files(repo, commit.commit_id)
            part = next(file for file in snapshot if file.relative_path == "part.step")
            assert part.sha256 == hashlib.sha256(payload).hexdigest()
            with ObjectStore(config).open_verified(repo, part.sha256) as file:
                assert file.read() == payload
        assert len(list((config.data_root / "repositories" / repo / "objects").glob("*/*"))) == 4


def test_commit_consumes_accepted_token_and_distinguishes_stale_from_no_changes(workspace) -> None:
    config, root = workspace
    file = root / "part.step"
    file.write_bytes(b"old")
    with VersionControlService.open(config) as service:
        old = service.register_project("project", root, ("step", "stl"), Task())
        repo = old.repo_id
        token = service.scan_changes(repo, Task()).token
        with pytest.raises(VersionControlError) as invalid:
            service.commit(repo, token, " ", Task())
        assert invalid.value.code == "INVALID_ARGUMENT"
        with pytest.raises(VersionControlError) as unchanged:
            service.commit(repo, token, "zero", Task())
        assert unchanged.value.code == "NO_CHANGES"
        with pytest.raises(VersionControlError) as consumed:
            service.commit(repo, token, "again", Task())
        assert consumed.value.code == "STALE_PREVIEW"
        file.write_bytes(b"change")
        token = service.scan_changes(repo, Task()).token
        file.write_bytes(b"old")
        with pytest.raises(VersionControlError) as reverted:
            service.commit(repo, token, "reverted", Task())
        assert reverted.value.code == "STALE_PREVIEW"
        assert service.get_history(repo) == [old]
        file.write_bytes(b"change")
        token = service.scan_changes(repo, Task()).token
        info = file.stat()
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        assert service.commit(repo, token, "same bytes after touch", Task()).version_number == 2


def test_busy_retries_and_independent_reader_sees_only_published_head(workspace, monkeypatch) -> None:
    config, root = workspace
    entered, release = Event(), Event()
    original = Projects.append_version

    def before_commit(self, *args, **kwargs):
        original(self, *args, **kwargs)
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(Projects, "append_version", before_commit)
    with VersionControlService.open(config) as service, ThreadPoolExecutor(1) as pool:
        old = service.register_project("project", root, ("step",), Task())
        repo = old.repo_id
        (root / "new.step").write_bytes(b"new")
        token = service.scan_changes(repo, Task()).token
        job = pool.submit(service.commit, repo, token, "v2", Task())
        try:
            assert entered.wait(10)
            assert service.get_history(repo) == [old]
            assert service.get_project(repo).head_commit_id == old.commit_id
            for action in (
                lambda: service.commit(repo, token, "duplicate", Task()),
                lambda: service.scan_changes(repo, Task()),
                lambda: service.update_file_types(repo, ["stl"]),
            ):
                with pytest.raises(VersionControlError) as error:
                    action()
                assert error.value.code == "REPOSITORY_BUSY"
        finally:
            release.set()
        v2 = job.result(timeout=10)
        assert service.get_history(repo) == [v2, old]


def test_busy_commit_does_not_consume_previous_preview(workspace) -> None:
    config, root = workspace
    entered, release = Event(), Event()
    blocked_scan = Task()

    def pause(progress: TaskProgress) -> None:
        if progress.phase == "枚举工程文件":
            entered.set()
            assert release.wait(10)
            blocked_scan.cancelled = True

    blocked_scan.callback = pause
    with VersionControlService.open(config) as service, ThreadPoolExecutor(1) as pool:
        v1 = service.register_project("project", root, ("step",), Task())
        (root / "new.step").write_bytes(b"new")
        repo = v1.repo_id
        preview = service.scan_changes(repo, Task())
        worker = pool.submit(service.scan_changes, repo, blocked_scan)
        try:
            assert entered.wait(10)
            with pytest.raises(VersionControlError) as busy:
                service.commit(repo, preview.token, "v2", Task())
            assert busy.value.code == "REPOSITORY_BUSY"
        finally:
            release.set()
        with pytest.raises(VersionControlError) as cancelled:
            worker.result(timeout=10)
        assert cancelled.value.code == "CANCELLED"
        assert service.commit(repo, preview.token, "v2", Task()).version_number == 2


@pytest.mark.parametrize("late", [False, True])
def test_zero_new_object_commit_respects_cancellation_boundary(workspace, monkeypatch, late: bool) -> None:
    config, root = workspace
    file = root / "only.step"
    file.write_bytes(b"old")
    task = Task()
    if late:
        original = Projects.append_version

        def after_sql(*args, **kwargs):
            original(*args, **kwargs)
            task.cancelled = True

        monkeypatch.setattr(Projects, "append_version", after_sql)
    else:
        def before_sql(progress: TaskProgress) -> None:
            if progress.phase == "发布版本":
                task.cancelled = True

        task.callback = before_sql
    with VersionControlService.open(config) as service:
        old = service.register_project("project", root, ("step",), Task())
        repo = old.repo_id
        file.unlink()
        token = service.scan_changes(repo, Task()).token
        if late:
            new = service.commit(repo, token, "delete all", task)
            assert new.file_count == 0 and new.changes.deleted == 1
            assert service.get_snapshot_files(repo, new.commit_id) == ()
        else:
            with pytest.raises(VersionControlError) as error:
                service.commit(repo, token, "cancel", task)
            assert error.value.code == "CANCELLED"
            assert service.get_history(repo) == [old]
            with pytest.raises(VersionControlError) as consumed:
                service.commit(repo, token, "retry", Task())
            assert consumed.value.code == "STALE_PREVIEW"
    assert RegistrationStaging(config.data_root).operation_ids() == ()


@pytest.mark.parametrize("missing", [False, True])
def test_commit_rejects_corrupt_unchanged_object_without_repair(workspace, missing: bool) -> None:
    config, root = workspace
    original = b"original"
    (root / "keep.step").write_bytes(original)
    with VersionControlService.open(config) as service:
        old = service.register_project("project", root, ("step",), Task())
        target = config.data_root / object_relative_path(old.repo_id, hashlib.sha256(original).hexdigest())
        if missing:
            target.unlink()
        else:
            target.write_bytes(b"tampered")
        (root / "new.step").write_bytes(b"new")
        token = service.scan_changes(old.repo_id, Task()).token
        with pytest.raises(VersionControlError) as corrupt:
            service.commit(old.repo_id, token, "v2", Task())
        assert corrupt.value.code == "REPOSITORY_CORRUPT"
        assert service.get_history(old.repo_id) == [old]
        assert not target.exists() if missing else target.read_bytes() == b"tampered"


def test_recovery_cleans_committed_v1_and_v2_when_head_has_advanced(workspace, monkeypatch) -> None:
    config, root = workspace
    file = root / "part.step"
    file.write_bytes(b"v1")

    def defer_cleanup(*args, **kwargs):
        return PermissionError("fixture keeps committed logs and staging")

    with monkeypatch.context() as patch, VersionControlService.open(config) as service:
        patch.setattr(VersionRegistration, "_cleanup", defer_cleanup)
        v1 = service.register_project("project", root, ("step",), Task())
        repo = v1.repo_id
        file.write_bytes(b"v2")
        v2 = service.commit(repo, service.scan_changes(repo, Task()).token, "v2", Task())
        patch.undo()
        file.write_bytes(b"v3")
        v3 = service.commit(repo, service.scan_changes(repo, Task()).token, "v3", Task())
        with service._database.connect() as db:
            assert {tuple(row) for row in db.execute(
                "SELECT operation_type,target_commit_id,state FROM publish_operations"
            )} == {("register", v1.commit_id, "COMMITTED"), ("commit", v2.commit_id, "COMMITTED")}
    for _ in range(2):
        with VersionControlService.open(config, require_recovered=True) as service:
            assert service.get_history(repo) == [v3, v2, v1]
            assert RegistrationStaging(config.data_root).operation_ids() == ()
            with service._database.connect() as db:
                assert db.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 0


_INTERRUPTED_COMMIT = """
import os
from pathlib import Path
import sys
from cad_library.config import VersionControlConfig
from cad_library.services.version_control_service import VersionControlService
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.services.version_registration import VersionRegistration

class Task:
    def is_cancelled(self):
        return False
    def report_progress(self, progress):
        pass

cut = sys.argv[3]
owner, name = {
    'first object': (ObjectStore, 'publish_staged'),
    'prepared': (VersionRegistration, '_prepare'),
    'committed': (VersionRegistration, '_commit_version'),
}[cut]
original = getattr(owner, name)
def interrupted(self, *args, **kwargs):
    original(self, *args, **kwargs)
    os._exit(47)
setattr(owner, name, interrupted)
with VersionControlService.open(VersionControlConfig(Path(sys.argv[1]))) as service:
    token = service.scan_changes(sys.argv[2], Task()).token
    service.commit(sys.argv[2], token, 'interrupted v2', Task())
"""


@pytest.mark.parametrize("cut", ["prepared", "first object", "committed"])
def test_interrupted_commit_reopens_without_partial_history(workspace, cut: str) -> None:
    config, root = workspace
    (root / "keep.step").write_bytes(b"retained")
    with VersionControlService.open(config) as service:
        old = service.register_project("project", root, ("step",), Task())
    (root / "new.step").write_bytes(b"new bytes")
    (root / "other.step").write_bytes(b"other bytes")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"))
    child = subprocess.run(
        [sys.executable, "-B", "-c", _INTERRUPTED_COMMIT, str(config.data_root), old.repo_id, cut],
        env=env, capture_output=True, timeout=25,
    )
    assert child.returncode == 47, child.stderr
    keep_new = cut == "committed"
    database = VersionControlDatabase(config)
    with database.lifetime(), database.connect() as db:
        assert [tuple(row) for row in db.execute(
            "SELECT operation_type, expected_head, state FROM publish_operations"
        )] == [("commit", old.commit_id, "COMMITTED" if keep_new else "PREPARED")]
    for _ in range(2):
        with VersionControlService.open(config, require_recovered=True) as service:
            history = service.get_history(old.repo_id)
            assert history[-1] == old and len(history) == (2 if keep_new else 1)
            with service._database.connect() as db:
                assert db.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 0
            assert RegistrationStaging(config.data_root).operation_ids() == ()
    store = ObjectStore(config)
    assert store.exists(old.repo_id, hashlib.sha256(b"retained").hexdigest())
    for content in (b"new bytes", b"other bytes"):
        assert store.exists(old.repo_id, hashlib.sha256(content).hexdigest()) == keep_new


def test_failed_publish_reopens_and_unknown_commit_result_is_reconciled(workspace, monkeypatch) -> None:
    config, root = workspace
    (root / "keep.step").write_bytes(b"retained")
    with VersionControlService.open(config) as service:
        old = service.register_project("project", root, ("step",), Task())
        (root / "new.step").write_bytes(b"new bytes")
        publish = ObjectStore.publish_staged

        def fail_after_rename(*args, **kwargs):
            publish(*args, **kwargs)
            raise VersionControlError("STORAGE_ERROR", "模拟发布失败。")

        with monkeypatch.context() as patch:
            patch.setattr(ObjectStore, "publish_staged", fail_after_rename)
            with pytest.raises(VersionControlError) as error:
                service.commit(old.repo_id, service.scan_changes(old.repo_id, Task()).token, "failure", Task())
            assert error.value.code == "STORAGE_ERROR"
    with VersionControlService.open(config, require_recovered=True) as service:
        assert service.get_history(old.repo_id) == [old]
        assert not ObjectStore(config).exists(old.repo_id, hashlib.sha256(b"new bytes").hexdigest())
        publish_metadata = VersionRegistration._commit_version

        def lost_response(*args, **kwargs):
            publish_metadata(*args, **kwargs)
            raise VersionControlError("REPOSITORY_ERROR", "模拟提交结果不明。")

        monkeypatch.setattr(VersionRegistration, "_commit_version", lost_response)
        result = service.commit(old.repo_id, service.scan_changes(old.repo_id, Task()).token, "success", Task())
        assert service.get_history(old.repo_id) == [result, old]


def test_recovery_keeps_prepared_evidence_when_expected_head_has_changed(workspace) -> None:
    config, root = workspace
    with VersionControlService.open(config) as service:
        v1 = service.register_project("project", root, ("step",), Task())
        (root / "new.step").write_bytes(b"new bytes")
        v2 = service.commit(v1.repo_id, service.scan_changes(v1.repo_id, Task()).token, "v2", Task())
    operation_id = uuid4().hex
    staging = RegistrationStaging(config.data_root)
    database = VersionControlDatabase(config)
    with database.lifetime(), database.transaction() as db:
        staging.create(operation_id)
        db.execute(
            "INSERT INTO publish_operations VALUES (?,?,'commit',?,?,'PREPARED',?)",
            (operation_id, v1.repo_id, v1.commit_id, uuid4().hex, v2.created_at),
        )
    with pytest.raises(VersionControlError, match="互相矛盾"):
        with VersionControlService.open(config, require_recovered=True):
            pytest.fail("A changed HEAD must prevent recovery from deleting evidence.")
    assert staging.path_for(operation_id).exists()
    with VersionControlService.open(config) as service:
        assert service.get_history(v1.repo_id) == [v2, v1]
        with service._database.connect() as db:
            assert db.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 1


def test_recovery_rejects_committed_record_outside_head_chain(workspace) -> None:
    config, root = workspace
    with VersionControlService.open(config) as service:
        head = service.register_project("project", root, ("step",), Task())
    operation_id, unattached_commit = uuid4().hex, uuid4().hex
    staging = RegistrationStaging(config.data_root)
    database = VersionControlDatabase(config)
    with database.lifetime(), database.transaction() as db:
        staging.create(operation_id)
        db.execute(
            "INSERT INTO commits VALUES (?,?,?,2,'orphan',?,0,0,0,0,0)",
            (head.repo_id, unattached_commit, head.commit_id, head.created_at),
        )
        db.execute(
            "INSERT INTO publish_operations VALUES (?,?,'commit',?,?,'COMMITTED',?)",
            (operation_id, head.repo_id, head.commit_id, unattached_commit, head.created_at),
        )
    for _ in range(2):
        with pytest.raises(VersionControlError, match="互相矛盾"):
            with VersionControlService.open(config, require_recovered=True):
                pytest.fail("Recovery must retain a logged commit outside the HEAD chain.")
        assert staging.path_for(operation_id).exists()
    with database.lifetime(), database.connect() as db:
        assert db.execute("SELECT head_commit_id FROM projects").fetchone()[0] == head.commit_id
        assert db.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 1
