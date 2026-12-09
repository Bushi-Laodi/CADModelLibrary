"""File-level comparison of persisted versions on Windows NTFS."""

import os
from pathlib import Path

import pytest

from cad_library.config import VersionControlConfig
from cad_library.contracts import TaskProgress
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.projects import Projects
from cad_library.services import version_control_service
from cad_library.services.version_control_service import VersionControlService

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Version control requires Windows NTFS")


class Task:
    cancelled = False

    def is_cancelled(self) -> bool:
        return self.cancelled

    def report_progress(self, progress: TaskProgress) -> None:
        pass


def _commit(service: VersionControlService, repo_id: str, message: str) -> str:
    preview = service.scan_changes(repo_id, Task())
    return service.commit(repo_id, preview.token, message, Task()).commit_id


def test_comparison_is_directional_and_reads_only_offline_snapshot_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = VersionControlConfig(tmp_path / "library")
    root = tmp_path / "engineering"
    root.mkdir()
    for path, payload in {
        "edit.step": b"old", "same.step": b"same", "gone.stl": b"gone", "move.step": b"move",
    }.items():
        (root / path).write_bytes(payload)

    with VersionControlService.open(config) as service:
        base = service.register_project("engineering", root, ("step", "stl"), Task())
        repo = base.repo_id
        (root / "edit.step").write_bytes(b"new")  # Same size, different digest.
        (root / "gone.stl").unlink()
        (root / "move.step").rename(root / "renamed.step")
        (root / "added.step").write_bytes(b"added")
        target = _commit(service, repo, "target")
        before = {file.relative_path: file for file in service.get_snapshot_files(repo, base.commit_id)}
        after = {file.relative_path: file for file in service.get_snapshot_files(repo, target)}
    root.rename(root.with_name("offline"))

    def unexpected_access(*args: object, **kwargs: object) -> None:
        pytest.fail("Comparing history must not access the workspace or object bytes")

    monkeypatch.setattr(version_control_service, "hold_root", unexpected_access)
    with VersionControlService.open(config) as service:
        monkeypatch.setattr(service._registration._objects, "open_verified", unexpected_access)
        forward = service.compare_versions(repo, base.commit_id, target, Task())
        reverse = service.compare_versions(repo, target, base.commit_id, Task())

    expected = [
        ("added.step", "ADDED"), ("edit.step", "MODIFIED"), ("gone.stl", "DELETED"),
        ("move.step", "DELETED"), ("renamed.step", "ADDED"),
    ]
    assert [(change.relative_path, change.status) for change in forward] == expected
    statuses = {"ADDED": "DELETED", "MODIFIED": "MODIFIED", "DELETED": "ADDED"}
    assert [(change.relative_path, change.status) for change in reverse] == [
        (path, statuses[status]) for path, status in expected
    ]
    for left, right in zip(forward, reverse, strict=True):
        path = left.relative_path
        assert left.before == right.after == before.get(path)
        assert left.after == right.before == after.get(path)
        assert left.removal_reason is right.removal_reason is None
    assert before["move.step"].sha256 == after["renamed.step"].sha256


def test_distinct_versions_with_equal_content_compare_empty(tmp_path: Path) -> None:
    root = tmp_path / "engineering"
    root.mkdir()
    file = root / "part.step"
    file.write_bytes(b"original")
    with VersionControlService.open(VersionControlConfig(tmp_path / "library")) as service:
        v1 = service.register_project("engineering", root, ("step",), Task())
        file.write_bytes(b"updated")
        _commit(service, v1.repo_id, "V2")
        file.write_bytes(b"original")
        v3 = _commit(service, v1.repo_id, "V3")
        assert service.compare_versions(v1.repo_id, v1.commit_id, v3, Task()) == ()


def test_invalid_unknown_and_cross_repository_ids(tmp_path: Path) -> None:
    root = tmp_path / "engineering"
    other_root = tmp_path / "other"
    root.mkdir()
    other_root.mkdir()
    with VersionControlService.open(VersionControlConfig(tmp_path / "library")) as service:
        version = service.register_project("engineering", root, ("step",), Task())
        other = service.register_project("other", other_root, ("step",), Task())
        for ids, code in (
            (("", version.commit_id, other.commit_id), "INVALID_ARGUMENT"),
            ((version.repo_id, " ", other.commit_id), "INVALID_ARGUMENT"),
            ((version.repo_id, version.commit_id, ""), "INVALID_ARGUMENT"),
            ((version.repo_id, version.commit_id, version.commit_id), "INVALID_ARGUMENT"),
            (("missing", version.commit_id, other.commit_id), "PROJECT_NOT_FOUND"),
            ((version.repo_id, version.commit_id, "missing"), "COMMIT_NOT_FOUND"),
            ((version.repo_id, version.commit_id, other.commit_id), "COMMIT_NOT_FOUND"),
            ((version.repo_id, other.commit_id, version.commit_id), "COMMIT_NOT_FOUND"),
        ):
            with pytest.raises(VersionControlError) as error:
                service.compare_versions(*ids, Task())
            assert error.value.code == code


@pytest.mark.parametrize("phase", ["before_read", "between_reads", "during_comparison"])
def test_comparison_cancellation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    root = tmp_path / "engineering"
    root.mkdir()
    with VersionControlService.open(VersionControlConfig(tmp_path / "library")) as service:
        base = service.register_project("engineering", root, ("step",), Task())
        (root / "a.step").write_bytes(b"a")
        (root / "b.step").write_bytes(b"b")
        target = _commit(service, base.repo_id, "target")

        task = Task()
        examined: list[str] = []
        snapshot = Projects.snapshot
        file_change = version_control_service.FileChange

        def read(projects: Projects, repo_id: str, commit_id: str):
            examined.append(commit_id)
            files = snapshot(projects, repo_id, commit_id)
            if phase == "between_reads":
                task.cancelled = True
            return files

        def change(*args):
            task.cancelled = True
            return file_change(*args)

        task.cancelled = phase == "before_read"
        monkeypatch.setattr(Projects, "snapshot", read)
        if phase == "during_comparison":
            monkeypatch.setattr(version_control_service, "FileChange", change)
        with pytest.raises(VersionControlError) as error:
            service.compare_versions(base.repo_id, base.commit_id, target, task)
        assert error.value.code == "CANCELLED"
        assert examined == {
            "before_read": [], "between_reads": [base.commit_id], "during_comparison": [base.commit_id, target],
        }[phase]
