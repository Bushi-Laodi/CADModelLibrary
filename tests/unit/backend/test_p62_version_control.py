"""P6.2 tests on isolated Windows NTFS workspaces and application roots."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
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
