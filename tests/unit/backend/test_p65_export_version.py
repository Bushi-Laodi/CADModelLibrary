"""NTFS tests for the full historical snapshot export."""

from collections.abc import Callable
import ctypes
from hashlib import sha256
import os
from pathlib import Path
import subprocess

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import ExportResult, TaskProgress
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.paths import object_relative_path
from cad_library.exceptions import VersionControlError
from cad_library.services.version_control_service import VersionControlService

pytestmark = pytest.mark.skipif(os.name != "nt", reason="P6.5 export requires Windows NTFS")


class Task:
    def __init__(self, on_progress: Callable[[TaskProgress], None] | None = None) -> None:
        self.cancelled = False
        self.on_progress = on_progress

    def is_cancelled(self) -> bool:
        return self.cancelled

    def report_progress(self, progress: TaskProgress) -> None:
        if self.on_progress is not None:
            self.on_progress(progress)


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[VersionControlConfig, Path]:
    root = tmp_path / "engineering"
    root.mkdir()
    return VersionControlConfig(tmp_path / "version_control"), root


def _stages(parent: Path) -> list[Path]:
    return list(parent.glob(".p6-export-*"))


def test_offline_export_preserves_old_version_bytes_and_relative_paths(workspace) -> None:
    config, root = workspace
    old_files = {"Parts/a.step": b"original model", "mesh.stl": b"mesh", "Parts/empty.stp": b""}
    for relative, contents in old_files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    target = root.parent / "history-v1"
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step", "stl"), Task())
        (root / "Parts/a.step").write_bytes(b"new model")
        (root / "mesh.stl").unlink()
        preview = service.scan_changes(v1.repo_id, Task())
        service.commit(v1.repo_id, preview.token, "v2", Task())
        snapshot = service.get_snapshot_files(v1.repo_id, v1.commit_id)
        root.rename(root.with_name("moved"))
        assert service.get_project(v1.repo_id).workspace_status == "UNAVAILABLE"
        assert service.export_version(v1.repo_id, v1.commit_id, target, Task()) == ExportResult(
            target, 3, sum(map(len, old_files.values())),
        )
    assert {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()} == old_files.keys()
    for file in snapshot:
        contents = (target / file.relative_path).read_bytes()
        assert contents == old_files[file.relative_path]
        assert (sha256(contents).hexdigest(), len(contents)) == (file.sha256, file.size_bytes)
    assert not _stages(target.parent)


def test_empty_snapshot_publishes_an_empty_directory(workspace) -> None:
    config, root = workspace
    target = root.parent / "empty"
    with VersionControlService.open(config) as service:
        v1 = service.register_project("empty", root, ("step",), Task())
        assert service.export_version(v1.repo_id, v1.commit_id, target, Task()) == ExportResult(target, 0, 0)
    assert target.is_dir() and not list(target.iterdir())
    assert not _stages(target.parent)


@pytest.mark.parametrize("occupant", ["directory", "file", "race"])
def test_export_conflict_preserves_existing_target(workspace, monkeypatch: pytest.MonkeyPatch, occupant: str) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"history")
    target = root.parent / "occupied"
    evidence = target if occupant == "file" else target / "keep.txt"

    def occupy() -> None:
        if occupant != "file":
            target.mkdir()
        evidence.write_bytes(b"keep the existing content")

    if occupant == "race":
        rename = windows.rename_no_replace

        def race(handle: int, destination: Path) -> None:
            occupy()
            rename(handle, destination)

        monkeypatch.setattr(windows, "rename_no_replace", race)
    else:
        occupy()
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task())
        assert error.value.code == "EXPORT_CONFLICT"
    assert evidence.read_bytes() == b"keep the existing content"
    assert not _stages(target.parent)


@pytest.mark.parametrize("late", [False, True])
def test_export_cancellation_boundary(workspace, monkeypatch: pytest.MonkeyPatch, late: bool) -> None:
    config, root = workspace
    (root / "Parts").mkdir()
    (root / "Parts/part.step").write_bytes(b"history")
    target = root.parent / "export"
    task = Task()
    if late:
        rename = windows.rename_no_replace

        def rename_then_cancel(handle: int, destination: Path) -> None:
            rename(handle, destination)
            task.cancelled = True

        monkeypatch.setattr(windows, "rename_no_replace", rename_then_cancel)
    else:
        def cancel(progress: TaskProgress) -> None:
            if progress.phase == "发布导出目录":
                task.cancelled = True

        task.on_progress = cancel
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        if late:
            assert service.export_version(v1.repo_id, v1.commit_id, target, task) == ExportResult(target, 1, 7)
            assert (target / "Parts/part.step").read_bytes() == b"history"
        else:
            with pytest.raises(VersionControlError) as error:
                service.export_version(v1.repo_id, v1.commit_id, target, task)
            assert error.value.code == "CANCELLED"
            assert not target.exists()
    assert task.cancelled and not _stages(target.parent)


@pytest.mark.parametrize("missing", [False, True])
def test_invalid_historical_object_prevents_publication(workspace, missing: bool) -> None:
    config, root = workspace
    (root / "a.step").write_bytes(b"first")
    (root / "b.step").write_bytes(b"second")
    target = root.parent / "failed"
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        damaged = config.data_root / object_relative_path(v1.repo_id, sha256(b"second").hexdigest())
        if missing:
            damaged.unlink()
        else:
            damaged.write_bytes(b"broken")
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task())
        assert error.value.code == "REPOSITORY_CORRUPT"
    assert not target.exists() and not _stages(target.parent)


def test_bound_destinations_and_reparse_parent_are_rejected(workspace) -> None:
    config, root = workspace
    other = root.with_name("other")
    outside = root.with_name("outside")
    junction = root.with_name("junction")
    other.mkdir()
    outside.mkdir()
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        service.register_project("other", other, ("step",), Task())
        root.rename(root.with_name("moved"))
        for target in (root, other / "new", config.data_root / "new", junction / "new"):
            with pytest.raises(VersionControlError) as error:
                service.export_version(v1.repo_id, v1.commit_id, target, Task())
            assert error.value.code == "UNSAFE_PATH"
            assert not target.exists()


@pytest.mark.parametrize("unsafe", ["../escape.step", "a.STEP/b.stp"])
def test_snapshot_path_escapes_and_case_conflicts_are_rejected(workspace, unsafe: str) -> None:
    config, root = workspace
    (root / "a.step").write_bytes(b"first")
    (root / "b.step").write_bytes(b"second")
    target = root.parent / "failed"
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with service._database.transaction() as db:
            db.execute("UPDATE snapshot_files SET relative_path=? WHERE relative_path='b.step'", (unsafe,))
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task())
        assert error.value.code == "UNSAFE_PATH"
    assert not target.exists() and not _stages(target.parent)


def test_export_does_not_publish_or_delete_unrecognized_staging_file(workspace) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"history")
    target = root.parent / "export"

    def add_unowned_file(progress: TaskProgress) -> None:
        if progress.phase == "校验导出文件":
            [stage] = _stages(target.parent)
            (stage / "foreign.txt").write_bytes(b"foreign")

    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task(add_unowned_file))
        assert error.value.code == "UNSAFE_PATH"
    assert not target.exists()
    [stage] = _stages(target.parent)
    assert list(stage.iterdir()) == [stage / "foreign.txt"]
    assert (stage / "foreign.txt").read_bytes() == b"foreign"


def test_export_hashes_actual_staging_bytes_before_publish(workspace) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"history")
    target = root.parent / "export"

    def alter_staging(progress: TaskProgress) -> None:
        if progress.phase == "校验导出文件":
            [stage] = _stages(target.parent)
            (stage / "part.step").write_bytes(b"altered")  # Same path, file identity and size.

    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task(alter_staging))
        assert error.value.code == "STORAGE_ERROR"
    assert not target.exists() and not _stages(target.parent)


def test_export_rolls_back_changes_after_final_verification(
    workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"history")
    target = root.parent / "export"
    rename = windows.rename_no_replace
    renames: list[Path] = []

    def change_just_before_rename(handle: int, destination: Path) -> None:
        renames.append(destination)
        if destination == target:
            [stage] = _stages(target.parent)
            # Same path, file identity and length; only a content check can catch this.
            (stage / "part.step").write_bytes(b"altered")
        rename(handle, destination)

    monkeypatch.setattr(windows, "rename_no_replace", change_just_before_rename)
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task())
        assert error.value.code == "STORAGE_ERROR"
    assert len(renames) == 2 and renames[0] == target
    assert not target.exists() and not _stages(target.parent)


def test_failed_rollback_warns_and_preserves_export_evidence(
    workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    config, root = workspace
    (root / "part.step").write_bytes(b"history")
    target = root.parent / "export"
    rename = windows.rename_no_replace

    def change_then_block_rollback(handle: int, destination: Path) -> None:
        if destination != target:
            raise ctypes.WinError(32)
        [stage] = _stages(target.parent)
        (stage / "part.step").write_bytes(b"altered")
        rename(handle, destination)

    monkeypatch.setattr(windows, "rename_no_replace", change_then_block_rollback)
    with VersionControlService.open(config) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, Task())
        assert error.value.code == "STORAGE_ERROR"
        assert error.value.message == "导出失败，目标目录可能残留未通过校验的文件，请勿使用"
        assert isinstance(error.value.__cause__, OSError)
        assert error.value.__cause__.winerror == 32
    assert (target / "part.step").read_bytes() == b"altered"
    assert "winerror=32" in caplog.text


@pytest.mark.parametrize("winerror", [32, 145, None])
def test_cancel_retries_empty_staging_root_cleanup_and_logs_windows_error(
    workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, winerror: int | None,
) -> None:
    config, root = workspace
    target = root.parent / "export"
    calls = 0
    delete = windows.delete_on_close
    task = Task()

    def cancel(progress: TaskProgress) -> None:
        if progress.phase == "发布导出目录":
            task.cancelled = True

    def transient_failure(handle: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            if winerror is not None:
                raise ctypes.WinError(winerror)
            return  # Simulate a successful disposition that has not removed the name.
        delete(handle)

    task.on_progress = cancel
    with VersionControlService.open(config) as service:
        v1 = service.register_project("empty", root, ("step",), Task())
        monkeypatch.setattr(windows, "delete_on_close", transient_failure)
        with pytest.raises(VersionControlError) as error:
            service.export_version(v1.repo_id, v1.commit_id, target, task)
        assert error.value.code == "CANCELLED"
    assert calls == 2
    assert not target.exists() and not _stages(target.parent)
    if winerror is not None:
        assert f"winerror={winerror}" in caplog.text
