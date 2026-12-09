"""NTFS coverage for rebind, integrity findings and historical preview copies."""

from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from uuid import uuid4

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import CommitRecord, TaskProgress
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import object_relative_path
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.projects import Binding, Projects
from cad_library.services.version_control_service import VersionControlService

pytestmark = pytest.mark.skipif(os.name != "nt", reason="P6.6 requires Windows NTFS")


class Task:
    def __init__(self, callback: Callable[[TaskProgress], None] | None = None) -> None:
        self.cancelled = False
        self.callback = callback

    def is_cancelled(self) -> bool:
        return self.cancelled

    def report_progress(self, progress: TaskProgress) -> None:
        if self.callback is not None:
            self.callback(progress)


@pytest.fixture
def roots(tmp_path: Path) -> tuple[VersionControlConfig, Path]:
    root = tmp_path / "engineering"
    root.mkdir()
    return VersionControlConfig(tmp_path / "library"), root


def _commit(service: VersionControlService, repo: str) -> CommitRecord:
    return service.commit(repo, service.scan_changes(repo, Task()).token, "second version", Task())


def test_history_preview_uses_requested_version_and_suffix_when_offline(roots) -> None:
    config, root = roots
    (root / "parts").mkdir()
    (root / "parts/model.STEP").write_bytes(b"first version")
    (root / "mesh.stl").write_bytes(b"removed in V2")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step", "stl"), Task())
        repo = v1.repo_id
        (root / "parts/model.STEP").write_bytes(b"second version")
        (root / "mesh.stl").unlink()
        v2 = _commit(service, repo)
        assert v2.parent_commit_id == v1.commit_id
        root.rename(root.with_name("moved"))
        first = service.prepare_preview(repo, v1.commit_id, "parts/model.STEP", Task())
        second = service.prepare_preview(repo, v2.commit_id, "parts/model.STEP", Task())
        deleted = service.prepare_preview(repo, v2.parent_commit_id, "mesh.stl", Task())
        assert first.local_path.suffix == second.local_path.suffix == ".STEP"
        assert first.local_path != second.local_path
        assert first.local_path.read_bytes() == b"first version" and first.commit_id == v1.commit_id
        assert second.local_path.read_bytes() == b"second version" and second.commit_id == v2.commit_id
        assert deleted.local_path.suffix == ".stl" and deleted.local_path.read_bytes() == b"removed in V2"
        assert deleted.commit_id == v1.commit_id and deleted.relative_path == "mesh.stl"
        service.release_preview(first.preview_id)
        service.release_preview(first.preview_id)
        assert not first.local_path.exists() and second.local_path.exists()
    assert not list((config.data_root / "previews").iterdir())


def test_preview_rejects_bad_requests_and_cancelled_copy_is_cleaned(roots) -> None:
    config, root = roots
    (root / "part.stp").write_bytes(b"bytes")
    other = root.with_name("other")
    other.mkdir()
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        foreign = service.register_project("other", other, ("step",), Task())
        for version, path, code in (
            (v1.commit_id, "../part.stp", "UNSAFE_PATH"),
            (v1.commit_id, "missing.stp", "SNAPSHOT_FILE_NOT_FOUND"),
            (foreign.commit_id, "part.stp", "COMMIT_NOT_FOUND"),
        ):
            with pytest.raises(VersionControlError) as error:
                service.prepare_preview(v1.repo_id, version, path, Task())
            assert error.value.code == code
        task = Task(lambda progress: setattr(task, "cancelled", True) if progress.completed == 1 else None)
        with pytest.raises(VersionControlError) as cancel:
            service.prepare_preview(v1.repo_id, v1.commit_id, "part.stp", task)
        assert cancel.value.code == "CANCELLED"
        assert not list((config.data_root / "previews").iterdir())
        with service._database.transaction() as db:
            db.execute("UPDATE snapshot_files SET relative_path='part.txt' WHERE repo_id=?", (v1.repo_id,))
        with pytest.raises(VersionControlError) as unsupported:
            service.prepare_preview(v1.repo_id, v1.commit_id, "part.txt", Task())
        assert unsupported.value.code == "PREVIEW_UNSUPPORTED"


def test_preview_corruption_has_no_temporary_copy(roots) -> None:
    config, root = roots
    data = b"good"
    (root / "part.stp").write_bytes(data)
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        stored = config.data_root / object_relative_path(v1.repo_id, sha256(data).hexdigest())
        stored.write_bytes(b"bad!")
        with pytest.raises(VersionControlError) as error:
            service.prepare_preview(v1.repo_id, v1.commit_id, "part.stp", Task())
        assert error.value.code == "REPOSITORY_CORRUPT"
    assert not list((config.data_root / "previews").iterdir())


def test_startup_recovers_only_owned_previews_after_process_exit(roots) -> None:
    config, root = roots
    (root / "part.stp").write_bytes(b"bytes")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
    script = """
import os, sys
from pathlib import Path
from cad_library.config import VersionControlConfig
from cad_library.services.version_control_service import VersionControlService
class Task:
    def is_cancelled(self): return False
    def report_progress(self, progress): pass
with VersionControlService.open(VersionControlConfig(Path(sys.argv[1]))) as service:
    service.prepare_preview(sys.argv[2], sys.argv[3], "part.stp", Task())
    os._exit(48)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"))
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(config.data_root), v1.repo_id, v1.commit_id],
        env=env, capture_output=True, timeout=20,
    )
    assert result.returncode == 48, result.stderr
    previews = config.data_root / "previews"
    [owned] = list(previews.iterdir())
    assert (owned / "model.stp").read_bytes() == b"bytes"
    foreign = previews / uuid4().hex
    foreign.mkdir()
    (foreign / "unknown.txt").write_bytes(b"keep")
    for _ in range(2):
        with VersionControlService.open(config) as service:
            assert service.get_history(v1.repo_id) == [v1]
            assert list(previews.iterdir()) == [foreign]
    assert (foreign / "unknown.txt").read_bytes() == b"keep"


def test_release_and_recovery_preserve_same_content_with_different_identity(roots) -> None:
    config, root = roots
    (root / "part.stp").write_bytes(b"bytes")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        preview = service.prepare_preview(v1.repo_id, v1.commit_id, "part.stp", Task())
        path = preview.local_path
        original = path.rename(root.with_name("original.stp"))
        path.write_bytes(original.read_bytes())
        with pytest.raises(VersionControlError) as failure:
            service.release_preview(preview.preview_id)
        assert failure.value.code == "UNSAFE_PATH"
    with VersionControlService.open(config):
        assert path.read_bytes() == original.read_bytes() == b"bytes"


def test_rebind_moved_ntfs_directory_preserves_history_and_accepts_zero_changes(roots) -> None:
    config, root = roots
    file = root / "part.step"
    file.write_bytes(b"v1")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        file.write_bytes(b"v2")
        v2 = _commit(service, v1.repo_id)
        old_snapshot = service.get_snapshot_files(v1.repo_id, v1.commit_id)
        with pytest.raises(VersionControlError) as same:
            service.preview_rebind(v1.repo_id, root.with_name("ENGINEERING"), Task())
        assert same.value.code == "INVALID_ARGUMENT"
        moved = root.with_name("moved")
        root.rename(moved)
        preview = service.preview_rebind(v1.repo_id, moved, Task())
        assert preview.kind == "rebind" and preview.summary.unchanged == 1
        with pytest.raises(VersionControlError) as wrong:
            service.commit(v1.repo_id, preview.token, "not a commit", Task())
        assert wrong.value.code == "STALE_PREVIEW"
        result = service.confirm_rebind(v1.repo_id, preview.token, Task())
        assert result.root_path == moved and result.head_commit_id == v2.commit_id
        assert result.workspace_status == "AVAILABLE"
        assert service.scan_changes(v1.repo_id, Task()).summary.unchanged == 1
    with VersionControlService.open(config) as service:
        assert service.get_project(v1.repo_id).root_path == moved
        assert service.get_history(v1.repo_id) == [v2, v1]
        assert service.get_snapshot_files(v1.repo_id, v1.commit_id) == old_snapshot


def test_rebind_rejects_stale_and_conflicting_candidates_and_keeps_original(roots) -> None:
    config, root = roots
    candidate = root.with_name("candidate")
    candidate.mkdir()
    file = candidate / "part.step"
    file.write_bytes(b"candidate")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step", "stl"), Task())
        repo = v1.repo_id
        scan = service.scan_changes(repo, Task())
        with pytest.raises(VersionControlError) as wrong:
            service.confirm_rebind(repo, scan.token, Task())
        assert wrong.value.code == "STALE_PREVIEW"
        preview = service.preview_rebind(repo, candidate, Task())
        file.write_bytes(b"changed")
        with pytest.raises(VersionControlError) as changed:
            service.confirm_rebind(repo, preview.token, Task())
        assert changed.value.code == "STALE_PREVIEW"
        preview = service.preview_rebind(repo, candidate, Task())
        candidate.rename(candidate.with_name("previous-candidate"))
        candidate.mkdir()
        file.write_bytes(b"changed")
        with pytest.raises(VersionControlError) as replaced:
            service.confirm_rebind(repo, preview.token, Task())
        assert replaced.value.code == "STALE_PREVIEW"
        preview = service.preview_rebind(repo, candidate, Task())
        service.register_project("other", candidate, ("step",), Task())
        with pytest.raises(VersionControlError) as conflict:
            service.confirm_rebind(repo, preview.token, Task())
        assert conflict.value.code == "ROOT_ALREADY_BOUND"
        with pytest.raises(VersionControlError) as conflict_preview:
            service.preview_rebind(repo, candidate, Task())
        assert conflict_preview.value.code == "ROOT_ALREADY_BOUND"
        assert service.get_project(repo).root_path == root and service.get_history(repo) == [v1]


def test_rebind_accepts_replacement_at_original_path(roots) -> None:
    config, root = roots
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        root.rename(root.with_name("previous"))
        root.mkdir()
        assert service.get_project(v1.repo_id).workspace_status == "UNAVAILABLE"
        preview = service.preview_rebind(v1.repo_id, root, Task())
        result = service.confirm_rebind(v1.repo_id, preview.token, Task())
        assert result.workspace_status == "AVAILABLE" and result.head_commit_id == v1.commit_id


def test_confirm_rebind_is_exclusive_and_cancelled_before_write(roots) -> None:
    config, root = roots
    candidate = root.with_name("candidate")
    candidate.mkdir()
    entered, resume = Event(), Event()

    def cancel(progress: TaskProgress) -> None:
        if progress.phase == "更新工程绑定":
            entered.set()
            assert resume.wait(10)
            task.cancelled = True

    task = Task(cancel)
    with VersionControlService.open(config) as service, ThreadPoolExecutor(1) as pool:
        v1 = service.register_project("engineering", root, ("step",), Task())
        repo = v1.repo_id
        token = service.preview_rebind(repo, candidate, Task()).token
        pending = pool.submit(service.confirm_rebind, repo, token, task)
        try:
            assert entered.wait(10)
            for call in (
                lambda: service.scan_changes(repo, Task()),
                lambda: service.update_file_types(repo, ("stl",)),
                lambda: service.commit(repo, token, "busy", Task()),
                lambda: service.confirm_rebind(repo, token, Task()),
            ):
                with pytest.raises(VersionControlError) as busy:
                    call()
                assert busy.value.code == "REPOSITORY_BUSY"
            assert service.get_history(repo) == [v1]
        finally:
            resume.set()
        with pytest.raises(VersionControlError) as cancel_error:
            pending.result(timeout=10)
        assert cancel_error.value.code == "CANCELLED"
        assert service.get_project(repo).root_path == root


def test_confirm_rebind_uses_transaction_result_after_late_cancellation(roots, monkeypatch) -> None:
    config, root = roots
    candidate = root.with_name("candidate")
    candidate.mkdir()
    task = Task()
    rebind = Projects.rebind

    def cancel_after_update(projects: Projects, expected: Binding, path: Path, key: str, now: str) -> Binding:
        result = rebind(projects, expected, path, key, now)
        task.cancelled = True
        return result

    monkeypatch.setattr(Projects, "rebind", cancel_after_update)
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        token = service.preview_rebind(v1.repo_id, candidate, Task()).token
        assert service.confirm_rebind(v1.repo_id, token, task).root_path == candidate
        assert service.get_project(v1.repo_id).root_path == candidate
        assert service.get_history(v1.repo_id) == [v1]


def test_integrity_reports_missing_and_corrupt_objects_once_without_repair(roots, monkeypatch) -> None:
    config, root = roots
    (root / "a.step").write_bytes(b"missing")
    (root / "copy.step").write_bytes(b"missing")
    (root / "b.step").write_bytes(b"original")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        repo = v1.repo_id
        assert service.verify_repository(repo, Task()).issues == ()
        root.rename(root.with_name("offline"))
        missing = sha256(b"missing").hexdigest()
        damaged = sha256(b"original").hexdigest()
        missing_path = config.data_root / object_relative_path(repo, missing)
        damaged_path = config.data_root / object_relative_path(repo, damaged)
        missing_path.unlink()
        damaged_path.write_bytes(b"altered!")
        original = ObjectStore.open_verified
        checks: Counter[str] = Counter()

        def count(self, repo_id, digest, *args, **kwargs):
            checks[digest] += 1
            return original(self, repo_id, digest, *args, **kwargs)

        monkeypatch.setattr(ObjectStore, "open_verified", count)
        report = service.verify_repository(repo, Task())
        assert report.repo_id == repo and checks == {missing: 1, damaged: 1}
        issues = {issue.object_hash: issue for issue in report.issues}
        assert issues[missing].code == "OBJECT_MISSING" and issues[missing].relative_path == "a.step"
        assert issues[damaged].code == "OBJECT_MISMATCH" and issues[damaged].commit_id == v1.commit_id
        assert not missing_path.exists() and damaged_path.read_bytes() == b"altered!"
        assert service.get_history(repo) == [v1]


def test_integrity_reports_metadata_and_cancellation(roots) -> None:
    config, root = roots
    file = root / "part.step"
    file.write_bytes(b"v1")
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        file.write_bytes(b"v2")
        v2 = _commit(service, v1.repo_id)
        task = Task(lambda progress: setattr(task, "cancelled", True) if progress.phase == "校验历史对象" else None)
        with pytest.raises(VersionControlError) as cancel:
            service.verify_repository(v1.repo_id, task)
        assert cancel.value.code == "CANCELLED"
        with closing(sqlite3.connect(service._database.path, isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE projects SET head_commit_id='missing' WHERE repo_id=?", (v1.repo_id,))
            db.execute("UPDATE commits SET parent_commit_id='missing' WHERE commit_id=?", (v2.commit_id,))
            db.execute("UPDATE commits SET file_count=2, added=2 WHERE commit_id=?", (v1.commit_id,))
            db.execute("DELETE FROM objects WHERE sha256=?", (sha256(b"v1").hexdigest(),))
        codes = {issue.code for issue in service.verify_repository(v1.repo_id, Task()).issues}
        assert {"HEAD_INVALID", "PARENT_INVALID", "SNAPSHOT_COUNT_MISMATCH", "OBJECT_REFERENCE_MISSING"} <= codes
