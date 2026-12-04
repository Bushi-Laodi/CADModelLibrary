from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from cad_library.contracts import (
    ChangeSummary,
    CommitDetail,
    CommitRecord,
    FileChange,
    PreviewSource,
    SnapshotFile,
    TaskProgress,
)


def test_history_dtos_preserve_deleted_file_and_source_version() -> None:
    previous = SnapshotFile("Parts/part.step", "a" * 64, 32)
    deletion = FileChange(previous.relative_path, "DELETED", previous, None, "MISSING_FROM_WORKSPACE")
    commit = CommitRecord(
        repo_id="repo",
        commit_id="v2",
        parent_commit_id="v1",
        version_number=2,
        message="Remove part",
        created_at="2026-12-04T00:00:00Z",
        file_count=0,
        changes=ChangeSummary(added=0, modified=0, deleted=1, unchanged=0),
    )
    detail = CommitDetail(commit, (deletion,))
    assert detail.commit.parent_commit_id == "v1"
    assert detail.commit.changes.deleted == 1
    assert detail.file_changes[0].before == previous
    assert detail.file_changes[0].after is None

    preview = PreviewSource("lease", commit.repo_id, "v1", previous.relative_path, Path("part.step"))
    assert preview.commit_id == detail.commit.parent_commit_id
    assert preview.relative_path == deletion.relative_path
    assert preview.local_path.suffix == ".step"
    with pytest.raises(FrozenInstanceError):
        setattr(preview, "commit_id", "v2")


def test_task_progress_can_represent_an_unknown_total() -> None:
    progress = TaskProgress(phase="scan", completed=2, total=None, unit="files")
    assert progress.total is None
    assert progress.unit == "files"
