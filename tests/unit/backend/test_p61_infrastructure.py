"""P6.1 local NTFS storage and independent SQLite work units."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import TaskProgress
from cad_library.core.storage.version_control.hashing import CHUNK_SIZE, hash_file
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.paths import (
    object_relative_path, relative_path, require_separate_workspace,
)
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.repositories.version_control.schema import APPLICATION_ID, TABLES

pytestmark = pytest.mark.skipif(os.name != "nt", reason="P6.1 storage requires Windows NTFS")


class Task:
    def __init__(self, cancel_at: int | None = None) -> None:
        self.progress: list[TaskProgress] = []
        self.cancel_at = cancel_at

    def is_cancelled(self) -> bool:
        return self.cancel_at is not None and bool(
            self.progress and self.progress[-1].completed >= self.cancel_at
        )

    def report_progress(self, progress: TaskProgress) -> None:
        self.progress.append(progress)


@pytest.fixture
def config(tmp_path: Path) -> VersionControlConfig:
    return VersionControlConfig.resolve(data_root=tmp_path / "vc")


def test_config_precedence_and_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CADMODELLIBRARY_P6_DATA_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "app"))
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "worktree"
    local = VersionControlConfig.resolve(workspace_root=workspace)
    assert local.data_root == workspace / "data" / "version_control"
    assert VersionControlConfig.resolve().data_root == tmp_path / "app/CADModelLibrary/version_control"
    monkeypatch.setenv("CADMODELLIBRARY_P6_DATA_ROOT", str(tmp_path / "override"))
    assert VersionControlConfig.resolve(workspace_root=workspace).data_root == tmp_path / "override"
    override = VersionControlConfig.resolve(data_root=tmp_path / "explicit")
    with VersionControlDatabase(local).lifetime(), VersionControlDatabase(override).lifetime():
        for config in (local, override):
            assert (config.data_root / "version_control.sqlite3").is_file()
            assert all((config.data_root / name).is_dir() for name in (
                "repositories", "staging", "previews", "locks",
            ))
    assert not (workspace / "data/database").exists()
    require_separate_workspace(local.data_root, override.data_root)
    with pytest.raises(VersionControlError, match="overlaps"):
        require_separate_workspace(workspace, local.data_root)


def test_invalid_config_and_directory_obstruction(tmp_path: Path) -> None:
    for value in ("relative", r"\\server\share\data", r"C:\safe\..\data", r"C:\AUX\data"):
        with pytest.raises(VersionControlError) as caught:
            VersionControlConfig(Path(value))
        assert caught.value.code == "UNSAFE_PATH"
    obstruction = tmp_path / "file"
    obstruction.write_bytes(b"keep")
    with pytest.raises(VersionControlError):
        with VersionControlDatabase(VersionControlConfig(obstruction / "vc")).lifetime():
            pytest.fail("A data root may not traverse a file.")
    assert obstruction.read_bytes() == b"keep"


def _project(connection: sqlite3.Connection, repo: str, key: str) -> None:
    connection.execute(
        """INSERT INTO projects (repo_id, name, root_path, root_key, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (repo, "Test Project", "test path", key, "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z"),
    )


def _commit(connection: sqlite3.Connection, repo: str, commit: str) -> None:
    connection.execute(
        "INSERT INTO commits VALUES (?, ?, NULL, 1, ?, ?, 0, 0, 0, 0, 0)",
        (repo, commit, "Test initial commit", "2026-12-04T00:00:00Z"),
    )


def test_schema_reopens_and_connections_are_independent(config: VersionControlConfig) -> None:
    database = VersionControlDatabase(config)
    with database.lifetime():
        with database.transaction() as writer:
            _project(writer, "repo", "identity")
            _commit(writer, "repo", "v1")
            writer.execute("UPDATE projects SET head_commit_id = ? WHERE repo_id = ?", ("v1", "repo"))
            with ThreadPoolExecutor(max_workers=1) as worker:
                def read_committed_count() -> int:
                    with database.connect() as reader:
                        assert reader.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                        return reader.execute("SELECT count(*) FROM projects").fetchone()[0]
                assert worker.submit(read_committed_count).result(timeout=10) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            writer.execute("SELECT 1")
        with pytest.raises(VersionControlError):
            with database.connect() as reader:
                _project(reader, "other", "other")
    reopened = VersionControlDatabase(config)
    with reopened.lifetime(), reopened.connect() as connection:
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        )} == TABLES
        assert tuple(connection.execute("SELECT repo_id, head_commit_id FROM projects").fetchone()) == (
            "repo", "v1",
        )


@pytest.mark.parametrize("violation", ["root", "head", "version", "parent", "object"])
def test_constraints_and_rollback(config: VersionControlConfig, violation: str) -> None:
    database = VersionControlDatabase(config)
    with database.lifetime():
        with database.transaction() as connection:
            _project(connection, "a", "key-a")
            _commit(connection, "a", "v1")
        with pytest.raises(VersionControlError) as caught:
            with database.transaction() as connection:
                _project(connection, "b", "key-b")
                if violation == "root":
                    _project(connection, "c", "key-a")
                elif violation == "head":
                    connection.execute("UPDATE projects SET head_commit_id='v1' WHERE repo_id='b'")
                elif violation == "version":
                    _commit(connection, "a", "duplicate-version")
                elif violation == "parent":
                    connection.execute(
                        "INSERT INTO commits VALUES ('b', 'v2', 'v1', 2, 'v2', '', 0, 0, 0, 0, 0)"
                    )
                elif violation == "object":
                    _commit(connection, "b", "v1")
                    connection.execute("INSERT INTO objects VALUES ('a', ?, 1, '')", ("a" * 64,))
                    connection.execute(
                        "INSERT INTO snapshot_files VALUES ('b', 'v1', 'a.step', ?)", ("a" * 64,),
                    )
        assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
        with database.connect() as connection:
            assert [row[0] for row in connection.execute("SELECT repo_id FROM projects")] == ["a"]


@pytest.mark.parametrize("pragma", ["user_version = 2", "application_id = 0x4341444C"])
def test_unknown_schema_is_rejected(config: VersionControlConfig, pragma: str) -> None:
    database = VersionControlDatabase(config)
    with database.lifetime():
        pass
    with closing(sqlite3.connect(database.path)) as connection:
        connection.execute(f"PRAGMA {pragma}")
    with pytest.raises(VersionControlError, match="Unsupported"):
        with database.lifetime():
            pytest.fail("The database identity must be rejected.")


def test_instance_lock_blocks_before_sqlite(config: VersionControlConfig) -> None:
    database = VersionControlDatabase(config)
    code = """
from pathlib import Path
import sys
from cad_library.config import VersionControlConfig
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.database import VersionControlDatabase
db = VersionControlDatabase(VersionControlConfig(Path(sys.argv[1])))
try:
    with db.lifetime():
        print('OPEN')
except VersionControlError as exc:
    print(exc.code)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"))
    args = [sys.executable, "-B", "-c", code, str(config.data_root)]
    with database.lifetime():
        result = subprocess.run(args, env=env, capture_output=True, text=True, check=True, timeout=20)
        assert result.stdout.strip() == "REPOSITORY_BUSY"
    result = subprocess.run(args, env=env, capture_output=True, text=True, check=True, timeout=20)
    assert result.stdout.strip() == "OPEN"


@pytest.mark.parametrize("size", [0, 17, 2 * CHUNK_SIZE + 1])
def test_hash_file_in_chunks(tmp_path: Path, size: int) -> None:
    source = tmp_path / "s.step"
    payload = b"a" * size
    source.write_bytes(payload)
    task = Task()
    assert hash_file(source, task) == (sha256(payload).hexdigest(), size)
    assert task.progress[0].completed == 0 and task.progress[-1].completed == size
    assert all(0 < later.completed - earlier.completed <= CHUNK_SIZE
               for earlier, later in zip(task.progress, task.progress[1:]))


def test_hash_missing_and_cancelled(tmp_path: Path) -> None:
    source = tmp_path / "s.step"
    with pytest.raises(VersionControlError) as missing:
        hash_file(source)
    assert missing.value.code == "STORAGE_ERROR"
    source.write_bytes(b"x" * (CHUNK_SIZE + 1))
    with pytest.raises(VersionControlError) as cancelled:
        hash_file(source, Task(cancel_at=CHUNK_SIZE))
    assert cancelled.value.code == "CANCELLED"


def test_object_roundtrip_dedup_and_corruption(config: VersionControlConfig, tmp_path: Path) -> None:
    store = ObjectStore(config)
    source = tmp_path / "s.step"
    source.write_bytes(b"first")
    digest = sha256(b"first").hexdigest()
    assert not store.exists("repo", digest)
    assert store.put_file("repo", source) == (digest, 5)
    path = config.data_root / object_relative_path("repo", digest)
    first_stat = path.stat()
    assert store.put_file("repo", source) == (digest, 5)
    assert path.stat().st_ino == first_stat.st_ino
    assert store.exists("repo", digest)
    assert not store.exists("other", digest)
    source.write_bytes(b"second")
    second, _ = store.put_file("repo", source)
    assert second != digest
    with store.open_verified("repo", digest, size_bytes=5) as reader:
        assert reader.read() == b"first"
    path.write_bytes(b"corrupt")
    with pytest.raises(VersionControlError) as caught:
        with store.open_verified("repo", digest):
            pytest.fail("A corrupt object must not be exposed.")
    assert caught.value.code == "REPOSITORY_CORRUPT"
    source.write_bytes(b"first")
    with pytest.raises(VersionControlError) as caught:
        store.put_file("repo", source)
    assert caught.value.code == "REPOSITORY_CORRUPT"
    assert path.read_bytes() == b"corrupt"
    assert list((config.data_root / "staging").iterdir()) == []


def test_cancelled_object_has_no_published_object(config: VersionControlConfig, tmp_path: Path) -> None:
    source = tmp_path / "s.step"
    payload = b"a" * (CHUNK_SIZE + 1)
    source.write_bytes(payload)
    store = ObjectStore(config)
    with pytest.raises(VersionControlError) as caught:
        store.put_file("repo", source, Task(cancel_at=CHUNK_SIZE))
    assert caught.value.code == "CANCELLED"
    assert not store.exists("repo", sha256(payload).hexdigest())
    assert list((config.data_root / "staging").iterdir()) == []


def test_competing_publish_keeps_existing_object(
    config: VersionControlConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "s.step"
    source.write_bytes(b"same")
    digest = sha256(b"same").hexdigest()
    target = config.data_root / object_relative_path("repo", digest)
    rename = os.rename
    competing_identity: int | None = None

    def concurrent_rename(staged: Path, destination: Path) -> None:
        nonlocal competing_identity
        assert destination == target and not destination.exists()
        with destination.open("xb") as competing:
            competing.write(b"same")
        competing_identity = destination.stat().st_ino
        rename(staged, destination)

    monkeypatch.setattr(os, "rename", concurrent_rename)
    assert ObjectStore(config).put_file("repo", source) == (digest, 4)
    assert target.stat().st_ino == competing_identity
    assert target.read_bytes() == b"same"
    assert list((config.data_root / "staging").iterdir()) == []


def test_publish_failure_cleans_staging(
    config: VersionControlConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "s.step"
    source.write_bytes(b"original")

    def deny_publish(staged: Path, destination: Path) -> None:
        raise PermissionError("Test publish failure.")

    monkeypatch.setattr(os, "rename", deny_publish)
    store = ObjectStore(config)
    with pytest.raises(VersionControlError) as caught:
        store.put_file("repo", source)
    assert caught.value.code == "STORAGE_ERROR"
    assert source.read_bytes() == b"original"
    assert not store.exists("repo", sha256(b"original").hexdigest())
    assert list((config.data_root / "staging").iterdir()) == []


@pytest.mark.parametrize("unsafe", [
    "/absolute.step", "C:/x.step", "../x.step", "dir/../x.step", "aux.stl",
    "Parts/COM¹.step", "Part /x.step", "name.", "a//b", r"a\b", "file:stream",
])
def test_unsafe_relative_paths(unsafe: str) -> None:
    assert relative_path("Parts/A.stp") == "Parts/A.stp"
    with pytest.raises(VersionControlError):
        relative_path(unsafe)


@pytest.mark.parametrize(("repo", "digest"), [
    ("../a", "a" * 64), ("nul", "a" * 64), ("repo", "Z" * 64), ("repo", "a" * 63),
])
def test_invalid_object_keys(repo: str, digest: str) -> None:
    with pytest.raises(VersionControlError):
        object_relative_path(repo, digest)


def test_junction_not_followed(config: VersionControlConfig, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "s.step"
    source.write_bytes(b"original")
    config.data_root.mkdir()
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(config.data_root / "repositories"), str(outside)],
        capture_output=True,
    )
    assert result.returncode == 0
    with pytest.raises(VersionControlError) as caught:
        ObjectStore(config).put_file("repo", source)
    assert caught.value.code == "UNSAFE_PATH"
    assert list(outside.iterdir()) == []


def test_symlink_not_followed(tmp_path: Path) -> None:
    target = tmp_path / "outside.step"
    target.write_bytes(b"original")
    link = tmp_path / "link.step"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if exc.winerror == 1314:
            pytest.skip("Windows symlink creation privilege is unavailable")
        raise
    with pytest.raises(VersionControlError) as caught:
        hash_file(link)
    assert caught.value.code == "UNSAFE_PATH"
