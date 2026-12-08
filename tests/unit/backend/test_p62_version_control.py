"""P6.2 tests on isolated Windows NTFS workspaces and application roots."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from uuid import uuid4

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import (
    check_sibling_names, directory_chain, object_relative_path, verify_child,
)
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging, StagedObject
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.projects import Projects
from cad_library.services.version_control_service import VersionControlService
from cad_library.services.version_registration import VersionRegistration

pytestmark = pytest.mark.skipif(os.name != "nt", reason="P6.2 requires Windows NTFS")


class Task:
    def __init__(self) -> None:
        self.progress: list[TaskProgress] = []
        self.cancelled = False

    def is_cancelled(self) -> bool:
        return self.cancelled

    def report_progress(self, progress: TaskProgress) -> None:
        self.progress.append(progress)


def _identity(path: Path) -> str:
    with windows.open_reader(path) as file:
        return windows.file_identity(windows.stream_handle(file))


def test_handle_identity_and_parent_validation(tmp_path: Path) -> None:
    parent = tmp_path / "Parts"
    parent.mkdir()
    first, second = parent / "a.step", tmp_path / "a.step"
    for path in (first, second):
        path.write_bytes(b"identical")
    with directory_chain(parent) as handle, directory_chain(parent.with_name("PARTS")) as alias:
        directory_id = windows.file_identity(handle)
        assert directory_id == windows.file_identity(alias)
        assert len(bytes.fromhex(directory_id.rsplit(":", 1)[1])) == 16
        with windows.open_reader(first) as valid, windows.open_reader(second) as elsewhere:
            verify_child(handle, windows.stream_handle(valid), first.name)
            with pytest.raises(VersionControlError) as error:
                verify_child(handle, windows.stream_handle(elsewhere), second.name)
            assert error.value.code == "UNSAFE_PATH"
    assert _identity(first) != _identity(second)


def test_windows_sibling_collision() -> None:
    check_sibling_names(["model.step", "Assembly", "different.stl"])
    with pytest.raises(VersionControlError) as error:
        check_sibling_names(["Parts", "unrelated.step", "PARTS"])
    assert error.value.code == "UNSAFE_PATH"


@pytest.fixture
def staged_object(tmp_path: Path) -> tuple[VersionControlConfig, RegistrationStaging, StagedObject]:
    config = VersionControlConfig(tmp_path / "vc")
    staging = RegistrationStaging(config.data_root)
    operation = uuid4().hex
    staging.create(operation)
    source = tmp_path / "source.step"
    source.write_bytes(b"original source bytes")
    with windows.open_reader(source) as stream:
        staged = staging.stage(operation, stream, Task())
    assert staged.file_id == _identity(staged.path)
    assert staged.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    return config, staging, staged


def test_staged_identity_survives_publish_and_owned_object_can_be_removed(staged_object) -> None:
    config, staging, staged = staged_object
    store = ObjectStore(config)
    target = config.data_root / object_relative_path("repo", staged.sha256)
    assert store.publish_staged("repo", staged)
    assert _identity(target) == staged.file_id
    assert not staged.path.exists()
    assert store.compensate("repo", staged.sha256, staged.file_id, is_referenced=lambda: False)
    assert not target.exists()
    staging.cleanup(staged.path.parent.name)
    staging.cleanup(staged.path.parent.name)
    assert not staged.path.parent.exists()


def test_publish_refuses_unconfirmed_stage_and_compensation_keeps_target(staged_object) -> None:
    config, _, staged = staged_object
    store = ObjectStore(config)
    with pytest.raises(VersionControlError):
        store.publish_staged("repo", replace(staged, file_id="unconfirmed"))
    assert not store.exists("repo", staged.sha256)
    store.publish_staged("repo", staged)
    assert not store.compensate("repo", staged.sha256, "unconfirmed", is_referenced=lambda: False)
    assert store.exists("repo", staged.sha256)


def test_racing_object_with_same_hash_is_not_claimed(staged_object, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, staged = staged_object
    store = ObjectStore(config)
    rename = os.rename
    target = config.data_root / object_relative_path("repo", staged.sha256)
    identity: str | None = None

    def race(source: Path, destination: Path) -> None:
        nonlocal identity
        assert target == destination
        target.write_bytes(source.read_bytes())
        identity = _identity(target)
        rename(source, destination)

    monkeypatch.setattr(os, "rename", race)
    assert not store.publish_staged("repo", staged)
    assert identity != staged.file_id
    assert not store.compensate("repo", staged.sha256, staged.file_id, is_referenced=lambda: False)
    assert _identity(target) == identity


def test_compensation_keeps_snapshot_referenced_object(staged_object) -> None:
    config, _, staged = staged_object
    store = ObjectStore(config)
    assert store.publish_staged("repo", staged)
    database = VersionControlDatabase(config)
    with database.lifetime(), database.transaction() as connection:
        connection.execute("INSERT INTO projects VALUES ('repo','name','root','key',NULL,'','',0)")
        connection.execute("INSERT INTO commits VALUES ('repo','v1',NULL,1,'init','',1,1,0,0,0)")
        connection.execute("INSERT INTO objects VALUES ('repo',?,?, '')", (staged.sha256, staged.size_bytes))
        connection.execute("INSERT INTO snapshot_files VALUES ('repo','v1','a.step',?)", (staged.sha256,))
        connection.execute("UPDATE projects SET head_commit_id='v1' WHERE repo_id='repo'")

        def is_referenced() -> bool:
            return connection.execute(
                "SELECT 1 FROM snapshot_files WHERE repo_id=? AND sha256=?", ("repo", staged.sha256),
            ).fetchone() is not None

        assert not store.compensate("repo", staged.sha256, staged.file_id, is_referenced=is_referenced)
        assert store.exists("repo", staged.sha256)


def test_unknown_staging_directory_is_preserved(tmp_path: Path) -> None:
    staging = RegistrationStaging(tmp_path / "vc")
    operation = uuid4().hex
    unknown = staging.path_for(operation)
    unknown.mkdir(parents=True)
    file = unknown / "evidence"
    file.write_bytes(b"untouched")
    with pytest.raises(VersionControlError):
        staging.cleanup(operation)
    assert file.read_bytes() == b"untouched"


@pytest.fixture
def registration_root(tmp_path: Path) -> tuple[VersionControlConfig, Path]:
    root = tmp_path / "CAD"
    root.mkdir()
    return VersionControlConfig(tmp_path / "vc"), root


def test_empty_registration_and_offline_history(registration_root) -> None:
    config, root = registration_root
    with VersionControlService.open(config) as service:
        version = service.register_project("  工程  ", root, ["step"], Task())
        project = service.get_project(version.repo_id)
        assert project.name == "工程" and project.head_commit_id == version.commit_id
        assert (version.version_number, version.parent_commit_id, version.message) == (1, None, "初始化工程")
        assert version.file_count == 0 and version.changes.added == 0
        root.rmdir()
        assert service.get_project(version.repo_id).workspace_status == "UNAVAILABLE"
        assert service.get_history(version.repo_id) == [version]
        assert service.get_commit_detail(version.repo_id, version.commit_id).file_changes == ()
        assert service.get_snapshot_files(version.repo_id, version.commit_id) == ()


def test_v1_is_atomic_and_objects_are_deduplicated(registration_root, monkeypatch: pytest.MonkeyPatch) -> None:
    config, root = registration_root
    (root / "Assembly").mkdir()
    (root / "Assembly" / "A.STP").write_bytes(b"same")
    (root / "A.step").write_bytes(b"same")
    (root / "mesh.STL").write_bytes(b"mesh")
    (root / "skip.txt").write_bytes(b"skip")
    create_v1 = Projects.create_v1
    with VersionControlService.open(config) as service:
        def during_transaction(self, *args, **kwargs) -> None:
            create_v1(self, *args, **kwargs)
            assert service.list_projects() == []

        monkeypatch.setattr(Projects, "create_v1", during_transaction)
        result = service.register_project("assembly", root, ("step", "stl"), Task())
        files = service.get_snapshot_files(result.repo_id, result.commit_id)
        assert [item.relative_path for item in files] == ["A.step", "Assembly/A.STP", "mesh.STL"]
        assert result.file_count == result.changes.added == 3
        assert files[0].sha256 == files[1].sha256
        assert len(list((config.data_root / "repositories" / result.repo_id / "objects").glob("*/*"))) == 2
        for item in files:
            source = (root / item.relative_path).read_bytes()
            assert item.sha256 == hashlib.sha256(source).hexdigest()
            with ObjectStore(config).open_verified(result.repo_id, item.sha256) as stream:
                assert stream.read() == source
        assert len(service.get_commit_detail(result.repo_id, result.commit_id).file_changes) == 3
        assert RegistrationStaging(config.data_root).operation_ids() == ()


def test_concurrent_registration_aliases(registration_root) -> None:
    config, root = registration_root
    barrier = Barrier(2)
    with VersionControlService.open(config) as service, ThreadPoolExecutor(2) as workers:
        def register(path: Path) -> str:
            barrier.wait(timeout=10)
            try:
                service.register_project("same", path, ("step",), Task())
                return "OK"
            except VersionControlError as exc:
                return exc.code

        jobs = [workers.submit(register, path) for path in (root, root.with_name(root.name.lower()))]
        assert sorted(job.result(timeout=15) for job in jobs) == ["OK", "ROOT_ALREADY_BOUND"]
        assert len(service.list_projects()) == 1


@pytest.mark.parametrize("nonempty", [False, True])
def test_registration_cancelled_after_prepared_before_publication(registration_root, nonempty: bool) -> None:
    config, root = registration_root
    if nonempty:
        (root / "a.stp").write_bytes(b"payload")

    class CancelBeforePublish(Task):
        def report_progress(self, progress: TaskProgress) -> None:
            super().report_progress(progress)
            if progress.phase == "发布初始版本":
                self.cancelled = True

    with VersionControlService.open(config) as service:
        with pytest.raises(VersionControlError) as error:
            service.register_project("v1", root, ("step",), CancelBeforePublish())
        assert error.value.code == "CANCELLED"
        assert service.list_projects() == []
    assert RegistrationStaging(config.data_root).operation_ids() == ()
    assert not list((config.data_root / "repositories").iterdir())


def test_late_cancel_does_not_abort_v1(registration_root, monkeypatch: pytest.MonkeyPatch) -> None:
    config, root = registration_root
    (root / "a.step").write_bytes(b"a")
    (root / "b.step").write_bytes(b"b")
    task = Task()
    publish = ObjectStore.publish_staged

    def trigger_cancel(self, *args):
        result = publish(self, *args)
        task.cancelled = True
        return result

    monkeypatch.setattr(ObjectStore, "publish_staged", trigger_cancel)
    with VersionControlService.open(config) as service:
        assert service.register_project("v1", root, ("step",), task).file_count == 2
        assert task.cancelled


_CHILD_REGISTRATION = """
import os
from pathlib import Path
import sys
from cad_library.config import VersionControlConfig
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging
from cad_library.exceptions import VersionControlError
from cad_library.services.version_control_service import VersionControlService
from cad_library.services.version_registration import VersionRegistration

class Task:
    def is_cancelled(self):
        return False
    def report_progress(self, progress):
        pass

cut = sys.argv[3]
owner, name = {
    'staging': (RegistrationStaging, 'stage'),
    'prepared': (VersionRegistration, '_prepare'),
    'object': (ObjectStore, 'publish_staged'),
    'committed': (VersionRegistration, '_commit'),
    'commit_ack': (VersionRegistration, '_commit'),
}[cut]
original = getattr(owner, name)
def interruption(self, *args, **kwargs):
    original(self, *args, **kwargs)
    if cut == 'commit_ack':
        raise VersionControlError('REPOSITORY_ERROR', 'simulated missing commit acknowledgement')
    os._exit(41)
setattr(owner, name, interruption)
with VersionControlService.open(VersionControlConfig(Path(sys.argv[1]))) as service:
    result = service.register_project('crash', Path(sys.argv[2]), ('step',), Task())
    assert result.file_count == 2
"""


def _launch_registration(config: VersionControlConfig, root: Path, cut: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"))
    return subprocess.run(
        [sys.executable, "-B", "-c", _CHILD_REGISTRATION, str(config.data_root), str(root), cut],
        env=env, capture_output=True, text=True, timeout=25,
    )


@pytest.mark.parametrize("cut", ["staging", "prepared", "object", "committed", "commit_ack"])
def test_registration_crash_recovery_is_idempotent(registration_root, cut: str) -> None:
    config, root = registration_root
    (root / "a.step").write_bytes(b"a")
    (root / "b.step").write_bytes(b"b")
    child = _launch_registration(config, root, cut)
    assert child.returncode == (0 if cut == "commit_ack" else 41), child.stderr
    expected_visible = cut in ("committed", "commit_ack")
    database = VersionControlDatabase(config)
    with database.lifetime(), database.connect() as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone()[0] == int(expected_visible)
        logs = [row[0] for row in db.execute("SELECT state FROM publish_operations")]
        assert logs == {
            "staging": [], "prepared": ["PREPARED"], "object": ["PREPARED"],
            "committed": ["COMMITTED"], "commit_ack": [],
        }[cut]
    for _ in range(2):
        with VersionControlService.open(config) as service:
            assert len(service.list_projects()) == int(expected_visible)
            if expected_visible:
                [project] = service.list_projects()
                files = service.get_snapshot_files(project.repo_id, project.head_commit_id)
                assert {file.relative_path for file in files} == {"a.step", "b.step"}
                for file in files:
                    with ObjectStore(config).open_verified(project.repo_id, file.sha256) as stream:
                        assert stream.read() == (root / file.relative_path).read_bytes()
            assert RegistrationStaging(config.data_root).operation_ids() == ()
    with database.lifetime(), database.connect() as db:
        assert db.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM publish_new_objects").fetchone()[0] == 0
    assert len(list((config.data_root / "repositories").glob("*/objects/*/*"))) == (
        2 if expected_visible else 0
    )


def test_second_object_failure_compensates_first(registration_root, monkeypatch: pytest.MonkeyPatch) -> None:
    config, root = registration_root
    (root / "a.step").write_bytes(b"a")
    (root / "b.step").write_bytes(b"b")
    original = ObjectStore.publish_staged
    calls = 0

    def fail_second(self, *args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise VersionControlError("STORAGE_ERROR", "模拟发布失败")
        return original(self, *args)

    monkeypatch.setattr(ObjectStore, "publish_staged", fail_second)
    with VersionControlService.open(config) as service:
        with pytest.raises(VersionControlError, match="模拟发布失败"):
            service.register_project("fail", root, ("step",), Task())
        assert service.list_projects() == []
    assert not list((config.data_root / "repositories").glob("*/objects/*/*"))
    assert RegistrationStaging(config.data_root).operation_ids() == ()


def test_unreadable_settlement_keeps_evidence_and_blocks_new_writes(
    registration_root, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, root = registration_root
    (root / "a.step").write_bytes(b"a")
    with VersionControlService.open(config) as service:
        unaffected = root.parent / "existing"
        unaffected.mkdir()
        previous = service.register_project("existing", unaffected, ("step",), Task())

        def fail(*args, **kwargs):
            raise VersionControlError("REPOSITORY_ERROR", "模拟提交或查询异常")

        with monkeypatch.context() as patch:
            patch.setattr(VersionRegistration, "_commit", fail)
            patch.setattr(VersionRegistration, "_state", fail)
            with pytest.raises(VersionControlError, match="无法确认注册结果"):
                service.register_project("pending", root, ("step",), Task())
        assert service.get_history(previous.repo_id) == [previous]
        assert RegistrationStaging(config.data_root).operation_ids()
        with pytest.raises(VersionControlError, match="待恢复"):
            service.register_project("blocked", root, ("step",), Task())
    with VersionControlService.open(config) as service:
        assert len(service.list_projects()) == 1
        assert RegistrationStaging(config.data_root).operation_ids() == ()


def test_committed_cleanup_failure_keeps_success(registration_root, monkeypatch: pytest.MonkeyPatch) -> None:
    config, root = registration_root
    with monkeypatch.context() as patch:
        def fail(*args):
            raise PermissionError("simulated cleanup failure")

        patch.setattr(RegistrationStaging, "cleanup", fail)
        with VersionControlService.open(config) as service:
            result = service.register_project("committed", root, ("step",), Task())
            assert service.get_history(result.repo_id) == [result]
    assert RegistrationStaging(config.data_root).operation_ids()
    with VersionControlService.open(config) as service:
        assert service.get_history(result.repo_id) == [result]
        assert RegistrationStaging(config.data_root).operation_ids() == ()
