"""In-memory mock implementation of contracts.VersionControlPort for P6 UI development.

Strictly conforms to the frozen P6 public contract in ``cad_library.contracts``
and ``cad_library.exceptions``. Never reads or writes P5/P6 SQLite databases or
real user project directories.

NOTE: All data returned by ``MockVersionControlService`` is in-memory mock data
for isolated frontend development and unit testing, NOT real backend persistence.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cad_library.contracts import (
    ChangePreview,
    ChangeSummary,
    CommitDetail,
    CommitRecord,
    ExportResult,
    FileChange,
    FileType,
    PreviewSource,
    ProjectRecord,
    RemovalReason,
    SnapshotFile,
    TaskContext,
    TaskProgress,
    VerificationIssue,
    VerifyReport,
)
from cad_library.exceptions import VersionControlError

_DEFAULT_FILE_TYPES: tuple[FileType, ...] = (
    FileType(
        id="step",
        label="STEP（.step、.stp）",
        extensions=(".step", ".stp"),
        enabled_by_default=True,
    ),
    FileType(
        id="stl",
        label="STL（.stl）",
        extensions=(".stl",),
        enabled_by_default=True,
    ),
)

_VALID_FILE_TYPE_IDS: frozenset[str] = frozenset(ft.id for ft in _DEFAULT_FILE_TYPES)


def _mock_sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _snapshot_file(relative_path: str, version_tag: str, size_bytes: int) -> SnapshotFile:
    return SnapshotFile(
        relative_path=relative_path,
        sha256=_mock_sha256(f"{relative_path}@{version_tag}"),
        size_bytes=size_bytes,
    )


def _normalize_root_key(root_path: Path) -> str:
    return str(root_path).replace("\\", "/").rstrip("/").casefold()


def _validate_file_type_ids(file_type_ids: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(file_type_ids, (list, tuple)) or len(file_type_ids) == 0:
        raise VersionControlError("INVALID_ARGUMENT", "请至少选择一种受管文件类型。")
    seen: set[str] = set()
    normalized: list[str] = []
    for raw_id in file_type_ids:
        if raw_id not in _VALID_FILE_TYPE_IDS:
            raise VersionControlError("INVALID_ARGUMENT", f"未知的文件类型：{raw_id}")
        if raw_id in seen:
            raise VersionControlError("INVALID_ARGUMENT", f"文件类型重复：{raw_id}")
        seen.add(raw_id)
        normalized.append(raw_id)
    return tuple(normalized)


@dataclass
class _MockRepoData:
    project: ProjectRecord
    commits: list[CommitRecord]  # Descending by version_number (latest first)
    details: dict[str, CommitDetail]
    snapshots: dict[str, tuple[SnapshotFile, ...]]
    config_revision: int = 1


def _build_default_repos() -> dict[str, _MockRepoData]:
    """Construct realistic mock repositories covering P6.1/P6.2 acceptance scenarios."""
    # --- 1. Engine Assembly (AVAILABLE, 3 versions) ---
    eng_asm_v1 = _snapshot_file("Assembly/Engine.step", "eng-v1", 2_450_120)
    eng_piston_v1 = _snapshot_file("Parts/Piston.step", "eng-v1", 842_300)
    eng_piston_v2 = _snapshot_file("Parts/Piston.step", "eng-v2", 918_640)
    eng_rod_v2 = _snapshot_file("Parts/ConnectingRod.stl", "eng-v2", 512_900)

    eng_c1 = CommitRecord(
        repo_id="repo-engine",
        commit_id="eng-c1",
        parent_commit_id=None,
        version_number=1,
        message="初始化工程",
        created_at="2026-12-02T09:40:00Z",
        file_count=2,
        changes=ChangeSummary(added=2, modified=0, deleted=0, unchanged=0),
    )
    eng_c2 = CommitRecord(
        repo_id="repo-engine",
        commit_id="eng-c2",
        parent_commit_id="eng-c1",
        version_number=2,
        message="优化活塞结构，新增连杆模型",
        created_at="2026-12-03T14:08:00Z",
        file_count=3,
        changes=ChangeSummary(added=1, modified=1, deleted=0, unchanged=1),
    )
    eng_c3 = CommitRecord(
        repo_id="repo-engine",
        commit_id="eng-c3",
        parent_commit_id="eng-c2",
        version_number=3,
        message="移除临时连杆 STL 模型",
        created_at="2026-12-04T16:20:00Z",
        file_count=2,
        changes=ChangeSummary(added=0, modified=0, deleted=1, unchanged=2),
    )

    eng_detail_1 = CommitDetail(
        commit=eng_c1,
        file_changes=(
            FileChange(
                relative_path=eng_asm_v1.relative_path,
                status="ADDED",
                before=None,
                after=eng_asm_v1,
                removal_reason=None,
            ),
            FileChange(
                relative_path=eng_piston_v1.relative_path,
                status="ADDED",
                before=None,
                after=eng_piston_v1,
                removal_reason=None,
            ),
        ),
    )
    eng_detail_2 = CommitDetail(
        commit=eng_c2,
        file_changes=(
            FileChange(
                relative_path=eng_rod_v2.relative_path,
                status="ADDED",
                before=None,
                after=eng_rod_v2,
                removal_reason=None,
            ),
            FileChange(
                relative_path=eng_piston_v2.relative_path,
                status="MODIFIED",
                before=eng_piston_v1,
                after=eng_piston_v2,
                removal_reason=None,
            ),
        ),
    )
    eng_detail_3 = CommitDetail(
        commit=eng_c3,
        file_changes=(
            FileChange(
                relative_path=eng_rod_v2.relative_path,
                status="DELETED",
                before=eng_rod_v2,
                after=None,
                removal_reason="MISSING_FROM_WORKSPACE",
            ),
        ),
    )

    eng_project = ProjectRecord(
        repo_id="repo-engine",
        name="发动机装配",
        root_path=Path("D:/CADProjects/EngineAssembly"),
        workspace_status="AVAILABLE",
        file_type_ids=("step", "stl"),
        head_commit_id="eng-c3",
        version_number=3,
        file_count=2,
        created_at="2026-12-02T09:40:00Z",
        last_commit_at="2026-12-04T16:20:00Z",
    )

    # --- 2. Robot Gripper (AVAILABLE, 2 versions with empty V1) ---
    grip_base_v2 = _snapshot_file("Parts/BasePlate.step", "grip-v2", 630_400)
    grip_jaw_v2 = _snapshot_file("Parts/Gripper.stl", "grip-v2", 320_180)

    grip_c1 = CommitRecord(
        repo_id="repo-gripper",
        commit_id="grip-c1",
        parent_commit_id=None,
        version_number=1,
        message="初始化工程",
        created_at="2026-12-03T11:05:00Z",
        file_count=0,
        changes=ChangeSummary(added=0, modified=0, deleted=0, unchanged=0),
    )
    grip_c2 = CommitRecord(
        repo_id="repo-gripper",
        commit_id="grip-c2",
        parent_commit_id="grip-c1",
        version_number=2,
        message="导入夹具和安装底板模型",
        created_at="2026-12-04T09:15:00Z",
        file_count=2,
        changes=ChangeSummary(added=2, modified=0, deleted=0, unchanged=0),
    )

    grip_detail_1 = CommitDetail(commit=grip_c1, file_changes=())
    grip_detail_2 = CommitDetail(
        commit=grip_c2,
        file_changes=(
            FileChange(
                relative_path=grip_base_v2.relative_path,
                status="ADDED",
                before=None,
                after=grip_base_v2,
                removal_reason=None,
            ),
            FileChange(
                relative_path=grip_jaw_v2.relative_path,
                status="ADDED",
                before=None,
                after=grip_jaw_v2,
                removal_reason=None,
            ),
        ),
    )

    grip_project = ProjectRecord(
        repo_id="repo-gripper",
        name="机器人夹具",
        root_path=Path("D:/CADProjects/RobotGripper"),
        workspace_status="AVAILABLE",
        file_type_ids=("step", "stl"),
        head_commit_id="grip-c2",
        version_number=2,
        file_count=2,
        created_at="2026-12-03T11:05:00Z",
        last_commit_at="2026-12-04T09:15:00Z",
    )

    # --- 3. Gearbox Housing (UNAVAILABLE workspace, 2 versions) ---
    gb_body_v1 = _snapshot_file("Housing/MainBody.step", "gb-v1", 1_920_000)
    gb_asm_v1 = _snapshot_file("Assembly/Gearbox.step", "gb-v1", 3_110_500)
    gb_body_v2 = _snapshot_file("Housing/MainBody.step", "gb-v2", 2_015_400)
    gb_cover_v2 = _snapshot_file("Housing/Cover.step", "gb-v2", 780_250)

    gb_c1 = CommitRecord(
        repo_id="repo-gearbox",
        commit_id="gb-c1",
        parent_commit_id=None,
        version_number=1,
        message="初始化工程",
        created_at="2026-12-01T15:22:00Z",
        file_count=2,
        changes=ChangeSummary(added=2, modified=0, deleted=0, unchanged=0),
    )
    gb_c2 = CommitRecord(
        repo_id="repo-gearbox",
        commit_id="gb-c2",
        parent_commit_id="gb-c1",
        version_number=2,
        message="调整箱体壁厚，补充上盖",
        created_at="2026-12-04T10:36:00Z",
        file_count=3,
        changes=ChangeSummary(added=1, modified=1, deleted=0, unchanged=1),
    )

    gb_detail_1 = CommitDetail(
        commit=gb_c1,
        file_changes=(
            FileChange(
                relative_path=gb_asm_v1.relative_path,
                status="ADDED",
                before=None,
                after=gb_asm_v1,
                removal_reason=None,
            ),
            FileChange(
                relative_path=gb_body_v1.relative_path,
                status="ADDED",
                before=None,
                after=gb_body_v1,
                removal_reason=None,
            ),
        ),
    )
    gb_detail_2 = CommitDetail(
        commit=gb_c2,
        file_changes=(
            FileChange(
                relative_path=gb_cover_v2.relative_path,
                status="ADDED",
                before=None,
                after=gb_cover_v2,
                removal_reason=None,
            ),
            FileChange(
                relative_path=gb_body_v2.relative_path,
                status="MODIFIED",
                before=gb_body_v1,
                after=gb_body_v2,
                removal_reason=None,
            ),
        ),
    )

    gb_project = ProjectRecord(
        repo_id="repo-gearbox",
        name="减速器箱体",
        root_path=Path("D:/CADProjects/Gearbox"),
        workspace_status="UNAVAILABLE",
        file_type_ids=("step", "stl"),
        head_commit_id="gb-c2",
        version_number=2,
        file_count=3,
        created_at="2026-12-01T15:22:00Z",
        last_commit_at="2026-12-04T10:36:00Z",
    )

    return {
        "repo-engine": _MockRepoData(
            project=eng_project,
            commits=[eng_c3, eng_c2, eng_c1],
            details={"eng-c1": eng_detail_1, "eng-c2": eng_detail_2, "eng-c3": eng_detail_3},
            snapshots={
                "eng-c1": (eng_asm_v1, eng_piston_v1),
                "eng-c2": (eng_asm_v1, eng_rod_v2, eng_piston_v2),
                "eng-c3": (eng_asm_v1, eng_piston_v2),
            },
        ),
        "repo-gripper": _MockRepoData(
            project=grip_project,
            commits=[grip_c2, grip_c1],
            details={"grip-c1": grip_detail_1, "grip-c2": grip_detail_2},
            snapshots={
                "grip-c1": (),
                "grip-c2": (grip_base_v2, grip_jaw_v2),
            },
        ),
        "repo-gearbox": _MockRepoData(
            project=gb_project,
            commits=[gb_c2, gb_c1],
            details={"gb-c1": gb_detail_1, "gb-c2": gb_detail_2},
            snapshots={
                "gb-c1": (gb_asm_v1, gb_body_v1),
                "gb-c2": (gb_asm_v1, gb_cover_v2, gb_body_v2),
            },
        ),
    }


def _build_default_scan_files(repo: _MockRepoData) -> tuple[FileChange, ...]:
    """Build deterministic mock scan changes sorted by POSIX ``relative_path``."""
    head_files = repo.snapshots.get(repo.project.head_commit_id, ())
    enabled_exts: set[str] = set()
    for ft in _DEFAULT_FILE_TYPES:
        if ft.id in repo.project.file_type_ids:
            enabled_exts.update(ext.lower() for ext in ft.extensions)

    if repo.project.repo_id == "repo-engine":
        added_valve = _snapshot_file("Parts/Valve.step", "eng-scan", 415_200)
        piston_old = next(
            (f for f in head_files if f.relative_path == "Parts/Piston.step"),
            _snapshot_file("Parts/Piston.step", "eng-v2", 918_640),
        )
        piston_new = _snapshot_file("Parts/Piston.step", "eng-scan", 940_120)
        asm_same = next(
            (f for f in head_files if f.relative_path == "Assembly/Engine.step"),
            _snapshot_file("Assembly/Engine.step", "eng-v1", 2_450_120),
        )
        missing_bolt = _snapshot_file("Parts/Bolt.step", "eng-v2", 68_400)
        disabled_mesh = _snapshot_file("Mesh/Preview.stl", "eng-v2", 210_000)

        changes: list[FileChange] = []
        if ".step" in enabled_exts:
            changes.append(
                FileChange(
                    relative_path=added_valve.relative_path,
                    status="ADDED",
                    before=None,
                    after=added_valve,
                    removal_reason=None,
                )
            )
            changes.append(
                FileChange(
                    relative_path=piston_new.relative_path,
                    status="MODIFIED",
                    before=piston_old,
                    after=piston_new,
                    removal_reason=None,
                )
            )
            changes.append(
                FileChange(
                    relative_path=missing_bolt.relative_path,
                    status="DELETED",
                    before=missing_bolt,
                    after=None,
                    removal_reason="MISSING_FROM_WORKSPACE",
                )
            )
            changes.append(
                FileChange(
                    relative_path=asm_same.relative_path,
                    status="UNCHANGED",
                    before=asm_same,
                    after=asm_same,
                    removal_reason=None,
                )
            )
        else:
            for snap in (piston_old, asm_same):
                changes.append(
                    FileChange(
                        relative_path=snap.relative_path,
                        status="DELETED",
                        before=snap,
                        after=None,
                        removal_reason="TRACKING_DISABLED",
                    )
                )

        changes.append(
            FileChange(
                relative_path=disabled_mesh.relative_path,
                status="DELETED",
                before=disabled_mesh,
                after=None,
                removal_reason="TRACKING_DISABLED",
            )
        )
        changes.sort(key=lambda fc: fc.relative_path)
        return tuple(changes)

    result: list[FileChange] = []
    for snap in head_files:
        suffix = Path(snap.relative_path).suffix.lower()
        if suffix not in enabled_exts:
            result.append(
                FileChange(
                    relative_path=snap.relative_path,
                    status="DELETED",
                    before=snap,
                    after=None,
                    removal_reason="TRACKING_DISABLED",
                )
            )
        else:
            result.append(
                FileChange(
                    relative_path=snap.relative_path,
                    status="UNCHANGED",
                    before=snap,
                    after=snap,
                    removal_reason=None,
                )
            )
    result.sort(key=lambda fc: fc.relative_path)
    return tuple(result)


def _summarize_changes(files: Sequence[FileChange]) -> ChangeSummary:
    added = sum(1 for f in files if f.status == "ADDED")
    modified = sum(1 for f in files if f.status == "MODIFIED")
    deleted = sum(1 for f in files if f.status == "DELETED")
    unchanged = sum(1 for f in files if f.status == "UNCHANGED")
    return ChangeSummary(
        added=added, modified=modified, deleted=deleted, unchanged=unchanged
    )


class MockVersionControlService:
    """Thread-safe in-memory VersionControlPort for P6.1/P6.2 UI development and testing.

    Provides deterministic synchronization, progress, cancellation, and failure
    hooks so automated UI tests never rely on real user directories or sleeping.
    """

    def __init__(self, *, empty: bool = False) -> None:
        self._lock = threading.Lock()
        self._repos: dict[str, _MockRepoData] = {} if empty else _build_default_repos()
        self._repo_seq: int = len(self._repos)
        self._token_seq: int = 0
        self._scanning_repos: set[str] = set()
        self._committing_repos: set[str] = set()
        self._rebinding_repos: set[str] = set()
        self._latest_previews: dict[str, tuple[ChangePreview, int]] = {}
        self._latest_rebind_previews: dict[str, tuple[ChangePreview, int]] = {}
        self._preview_seq: int = 0
        self._active_previews: dict[str, Path] = {}
        self._preview_tmp_dir: Path | None = None

        # Deterministic test hooks (never used in production UI flows)
        self.list_projects_error: VersionControlError | None = None
        self.list_file_types_error: VersionControlError | None = None
        self.fail_detail_once: dict[tuple[str, str], VersionControlError] = {}
        self.fail_project_once: dict[str, VersionControlError] = {}
        self.fail_history_once: dict[str, VersionControlError] = {}
        self.fail_snapshot_once: dict[tuple[str, str], VersionControlError] = {}
        self.history_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.project_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.detail_gates: dict[tuple[str, str], tuple[threading.Event, threading.Event]] = {}
        self.snapshot_gates: dict[tuple[str, str], tuple[threading.Event, threading.Event]] = {}

        # P6.2 deterministic hooks
        self.register_error: VersionControlError | None = None
        self.register_gate: tuple[threading.Event, threading.Event] | None = None
        self.register_publish_gate: tuple[threading.Event, threading.Event] | None = None
        self.register_progress_steps: list[TaskProgress] | None = None
        self.register_files_by_root: dict[str, tuple[SnapshotFile, ...]] = {}

        self.update_file_types_error: VersionControlError | None = None
        self.update_file_types_gate: tuple[threading.Event, threading.Event] | None = None
        self.update_file_types_calls: list[tuple[str, tuple[str, ...]]] = []

        self.scan_error: VersionControlError | None = None
        self.scan_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.scan_progress_steps: list[TaskProgress] | None = None
        self.custom_scan_files: dict[str, tuple[FileChange, ...]] = {}
        self.scan_calls: list[str] = []

        # P6.3 deterministic hooks
        self.commit_error: VersionControlError | None = None
        self.commit_error_once: dict[str, VersionControlError] = {}
        self.commit_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.commit_publish_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.commit_progress_steps: list[TaskProgress] | None = None
        self.commit_calls: list[tuple[str, str, str]] = []

        # P6.4 deterministic hooks
        self.compare_error: VersionControlError | None = None
        self.compare_error_once: dict[str, VersionControlError] = {}
        self.compare_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.compare_calls: list[tuple[str, str, str]] = []

        # P6.5 deterministic hooks
        self.export_error: VersionControlError | None = None
        self.export_error_once: dict[str, VersionControlError] = {}
        self.export_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.export_publish_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.export_progress_steps: list[TaskProgress] | None = None
        self.export_calls: list[tuple[str, str, Path]] = []
        self.exported_targets: set[str] = set()

        # P6.6 deterministic hooks
        self.rebind_preview_error: VersionControlError | None = None
        self.rebind_preview_error_once: dict[str, VersionControlError] = {}
        self.rebind_preview_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.rebind_confirm_error: VersionControlError | None = None
        self.rebind_confirm_error_once: dict[str, VersionControlError] = {}
        self.rebind_confirm_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.rebind_publish_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.custom_rebind_files: dict[str, tuple[FileChange, ...]] = {}
        self.rebind_confirm_calls: list[tuple[str, str]] = []

        self.verify_error: VersionControlError | None = None
        self.verify_error_once: dict[str, VersionControlError] = {}
        self.verify_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.verify_issues: dict[str, tuple[VerificationIssue, ...]] = {}
        self.verify_calls: list[str] = []

        self.preview_error: VersionControlError | None = None
        self.preview_error_once: dict[tuple[str, str, str], VersionControlError] = {}
        self.preview_gates: dict[tuple[str, str, str], tuple[threading.Event, threading.Event]] = {}
        self.preview_fixture_by_key: dict[tuple[str, str, str], Path] = {}
        self.prepare_preview_calls: list[tuple[str, str, str]] = []
        self.released_preview_ids: list[str] = []

    def set_removal_reason(
        self, repo_id: str, commit_id: str, relative_path: str, reason: RemovalReason
    ) -> None:
        """Test helper to adjust a deleted item's removal_reason in mock data."""
        with self._lock:
            repo = self._repos[repo_id]
            detail = repo.details[commit_id]
            updated = tuple(
                FileChange(
                    relative_path=fc.relative_path,
                    status=fc.status,
                    before=fc.before,
                    after=fc.after,
                    removal_reason=reason if fc.relative_path == relative_path else fc.removal_reason,
                )
                for fc in detail.file_changes
            )
            repo.details[commit_id] = CommitDetail(commit=detail.commit, file_changes=updated)

    # ------------------------------------------------- VersionControlPort read ops

    def list_projects(self) -> list[ProjectRecord]:
        with self._lock:
            err = self.list_projects_error
            if err is not None:
                raise err
            return [repo.project for repo in self._repos.values()]

    def get_project(self, repo_id: str) -> ProjectRecord:
        gate = self.project_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            transient_err = self.fail_project_once.pop(repo_id, None)
            if transient_err is not None:
                raise transient_err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            return repo.project

    def list_file_types(self) -> tuple[FileType, ...]:
        with self._lock:
            if self.list_file_types_error is not None:
                raise self.list_file_types_error
        return _DEFAULT_FILE_TYPES

    def get_history(self, repo_id: str) -> list[CommitRecord]:
        gate = self.history_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            transient_err = self.fail_history_once.pop(repo_id, None)
            if transient_err is not None:
                raise transient_err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            return list(repo.commits)

    def get_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail:
        key = (repo_id, commit_id)
        gate = self.detail_gates.get(key)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            transient_err = self.fail_detail_once.pop(key, None)
            if transient_err is not None:
                raise transient_err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            detail = repo.details.get(commit_id)
            if detail is None:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到提交：{commit_id}"
                )
            return detail

    def get_snapshot_files(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]:
        key = (repo_id, commit_id)
        gate = self.snapshot_gates.get(key)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            transient_err = self.fail_snapshot_once.pop(key, None)
            if transient_err is not None:
                raise transient_err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            files = repo.snapshots.get(commit_id)
            if files is None:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到提交：{commit_id}"
                )
            return files

    # ------------------------------------------------- P6.2 operations (Mock)

    def register_project(
        self,
        name: str,
        root_path: Path,
        file_type_ids: Sequence[str],
        task: TaskContext,
    ) -> CommitRecord:
        clean_name = name.strip()
        if not clean_name:
            raise VersionControlError("INVALID_ARGUMENT", "工程名称不能为空。")
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise VersionControlError("INVALID_ARGUMENT", "工程根目录必须是有效的绝对路径。")
        validated_types = _validate_file_type_ids(file_type_ids)

        if self.register_error is not None:
            raise self.register_error

        norm_key = _normalize_root_key(root_path)
        with self._lock:
            for existing in self._repos.values():
                if _normalize_root_key(existing.project.root_path) == norm_key:
                    raise VersionControlError(
                        "ROOT_ALREADY_BOUND",
                        "该工程目录已绑定到其他工程，请重新选择目录。",
                    )

        steps = self.register_progress_steps
        if steps is None:
            steps = [
                TaskProgress(phase="正在扫描工程目录", completed=0, total=None, unit="files"),
                TaskProgress(phase="正在计算文件哈希", completed=1, total=1, unit="files"),
            ]

        for step in steps:
            if task.is_cancelled():
                raise VersionControlError("CANCELLED", "工程注册已取消。")
            task.report_progress(step)

        if self.register_gate is not None:
            started, release = self.register_gate
            started.set()
            release.wait(timeout=5.0)

        # Final cancellation cutoff point before entering publish phase (§4.1).
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "工程注册已取消。")

        task.report_progress(
            TaskProgress(phase="正在发布初始版本 V1", completed=0, total=None, unit="files")
        )
        if self.register_publish_gate is not None:
            pub_started, pub_release = self.register_publish_gate
            pub_started.set()
            pub_release.wait(timeout=5.0)

        with self._lock:
            for existing in self._repos.values():
                if _normalize_root_key(existing.project.root_path) == norm_key:
                    raise VersionControlError(
                        "ROOT_ALREADY_BOUND",
                        "该工程目录已绑定到其他工程，请重新选择目录。",
                    )
            self._repo_seq += 1
            repo_id = f"repo-mock-{self._repo_seq}"
            commit_id = f"{repo_id}-c1"
            timestamp = f"2026-12-08T10:00:{self._repo_seq % 60:02d}Z"

            snap_files = tuple(
                sorted(
                    self.register_files_by_root.get(norm_key, ()),
                    key=lambda sf: sf.relative_path,
                )
            )
            file_changes = tuple(
                FileChange(
                    relative_path=sf.relative_path,
                    status="ADDED",
                    before=None,
                    after=sf,
                    removal_reason=None,
                )
                for sf in snap_files
            )
            commit = CommitRecord(
                repo_id=repo_id,
                commit_id=commit_id,
                parent_commit_id=None,
                version_number=1,
                message="初始化工程",
                created_at=timestamp,
                file_count=len(snap_files),
                changes=ChangeSummary(
                    added=len(snap_files), modified=0, deleted=0, unchanged=0
                ),
            )
            project = ProjectRecord(
                repo_id=repo_id,
                name=clean_name,
                root_path=root_path,
                workspace_status="AVAILABLE",
                file_type_ids=validated_types,
                head_commit_id=commit_id,
                version_number=1,
                file_count=len(snap_files),
                created_at=timestamp,
                last_commit_at=timestamp,
            )
            self._repos[repo_id] = _MockRepoData(
                project=project,
                commits=[commit],
                details={commit_id: CommitDetail(commit=commit, file_changes=file_changes)},
                snapshots={commit_id: snap_files},
            )
            return commit

    def update_file_types(
        self, repo_id: str, file_type_ids: Sequence[str]
    ) -> ProjectRecord:
        validated_types = _validate_file_type_ids(file_type_ids)
        if self.update_file_types_gate is not None:
            started, release = self.update_file_types_gate
            started.set()
            release.wait(timeout=5.0)
        if self.update_file_types_error is not None:
            raise self.update_file_types_error

        with self._lock:
            self.update_file_types_calls.append((repo_id, validated_types))
            if repo_id in self._committing_repos:
                raise VersionControlError(
                    "REPOSITORY_BUSY", "该工程正在提交版本，请稍后再修改文件类型。"
                )
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            # Order-only differences count as no-op (§3).
            if frozenset(validated_types) == frozenset(repo.project.file_type_ids):
                return repo.project
            updated_project = replace(repo.project, file_type_ids=validated_types)
            repo.project = updated_project
            repo.config_revision += 1
            self._latest_previews.pop(repo_id, None)
            return updated_project

    def scan_changes(self, repo_id: str, task: TaskContext) -> ChangePreview:
        with self._lock:
            self.scan_calls.append(repo_id)
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            if repo_id in self._scanning_repos or repo_id in self._committing_repos:
                raise VersionControlError(
                    "REPOSITORY_BUSY", "该工程正在执行其他操作，请稍后重试。"
                )
            self._scanning_repos.add(repo_id)
            project = repo.project
            start_config_rev = repo.config_revision
            start_head = repo.project.head_commit_id

        try:
            if self.scan_error is not None:
                raise self.scan_error

            if project.workspace_status != "AVAILABLE":
                raise VersionControlError(
                    "ROOT_UNAVAILABLE", "工程目录不可用，请检查目录访问权限或重新绑定。"
                )

            steps = self.scan_progress_steps
            if steps is None:
                steps = [
                    TaskProgress(phase="正在枚举工作区文件", completed=0, total=None, unit="files"),
                    TaskProgress(phase="正在计算文件哈希", completed=2, total=4, unit="files"),
                    TaskProgress(phase="正在比对当前版本差异", completed=4, total=4, unit="files"),
                ]

            for step in steps:
                if task.is_cancelled():
                    raise VersionControlError("CANCELLED", "扫描已取消。")
                task.report_progress(step)

            gate = self.scan_gates.get(repo_id)
            if gate is not None:
                started, release = gate
                started.set()
                release.wait(timeout=5.0)

            with self._lock:
                if task.is_cancelled():
                    raise VersionControlError("CANCELLED", "扫描已取消。")
                repo = self._repos.get(repo_id)
                if repo is None:
                    raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
                if (
                    repo.config_revision != start_config_rev
                    or repo.project.head_commit_id != start_head
                ):
                    raise VersionControlError(
                        "SCAN_INCOMPLETE", "扫描期间工程配置或版本发生变化，请重新扫描。"
                    )
                self._token_seq += 1
                token = f"mock-scan-token-{repo_id}-{repo.config_revision}-{self._token_seq}"
                custom = self.custom_scan_files.get(repo_id)
                if custom is not None:
                    files = tuple(sorted(custom, key=lambda fc: fc.relative_path))
                else:
                    files = _build_default_scan_files(repo)
                summary = _summarize_changes(files)
                preview = ChangePreview(
                    repo_id=repo_id,
                    base_commit_id=repo.project.head_commit_id,
                    root_path=repo.project.root_path,
                    kind="commit",
                    token=token,
                    summary=summary,
                    files=files,
                )
                self._latest_previews[repo_id] = (preview, repo.config_revision)
                return preview
        finally:
            with self._lock:
                self._scanning_repos.discard(repo_id)

    # ------------------------------------------------- P6.3 commit (Mock)

    def commit(
        self, repo_id: str, preview_token: str, message: str, task: TaskContext,
    ) -> CommitRecord:
        if not isinstance(message, str) or "\x00" in message or not message.strip():
            raise VersionControlError("INVALID_ARGUMENT", "提交备注不能为空且不能包含无效字符。")
        if not isinstance(preview_token, str) or not preview_token.strip():
            raise VersionControlError("INVALID_ARGUMENT", "缺少有效的扫描确认令牌。")
        clean_message = message.strip()

        with self._lock:
            self.commit_calls.append((repo_id, preview_token, clean_message))
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")

            # Pre-acceptance errors (INVALID_ARGUMENT / REPOSITORY_BUSY) preserve token.
            pre_err = self.commit_error_once.get(repo_id)
            if pre_err is not None and pre_err.code in ("INVALID_ARGUMENT", "REPOSITORY_BUSY"):
                self.commit_error_once.pop(repo_id, None)
                raise pre_err
            if self.commit_error is not None and self.commit_error.code in (
                "INVALID_ARGUMENT",
                "REPOSITORY_BUSY",
            ):
                raise self.commit_error

            if repo_id in self._scanning_repos or repo_id in self._committing_repos:
                raise VersionControlError(
                    "REPOSITORY_BUSY", "该工程已有正在进行的任务，请稍后重试。"
                )

            latest = self._latest_previews.get(repo_id)
            if (
                latest is None
                or latest[0].token != preview_token
                or latest[0].kind != "commit"
                or latest[0].base_commit_id != repo.project.head_commit_id
                or latest[1] != repo.config_revision
            ):
                raise VersionControlError(
                    "STALE_PREVIEW", "扫描结果已过期，请重新扫描并确认后再提交。"
                )

            # Consume token once attempt is accepted (§3.2).
            preview, _preview_config_rev = self._latest_previews.pop(repo_id)
            self._committing_repos.add(repo_id)

        try:
            with self._lock:
                post_err = self.commit_error_once.pop(repo_id, None) or self.commit_error
            if post_err is not None:
                raise post_err

            steps = self.commit_progress_steps
            if steps is None:
                steps = [
                    TaskProgress(phase="正在复验工作区清单", completed=0, total=None, unit="files"),
                    TaskProgress(phase="正在保存对象并写入版本", completed=1, total=2, unit="files"),
                    TaskProgress(phase="正在完成版本发布", completed=2, total=2, unit="files"),
                ]

            for step in steps:
                if task.is_cancelled():
                    raise VersionControlError("CANCELLED", "提交已取消。")
                task.report_progress(step)

            gate = self.commit_gates.get(repo_id)
            if gate is not None:
                started, release = gate
                started.set()
                release.wait(timeout=5.0)

            if task.is_cancelled():
                raise VersionControlError("CANCELLED", "提交已取消。")

            s = preview.summary
            if s.added == 0 and s.modified == 0 and s.deleted == 0:
                raise VersionControlError("NO_CHANGES", "没有可提交的文件变化。")

            # Publish phase: once entered, cancellation no longer aborts the commit (§4.1).
            pub_gate = self.commit_publish_gates.get(repo_id)
            if pub_gate is not None:
                pub_started, pub_release = pub_gate
                pub_started.set()
                pub_release.wait(timeout=5.0)

            with self._lock:
                repo = self._repos.get(repo_id)
                if repo is None:
                    raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")

                new_version = repo.project.version_number + 1
                new_commit_id = f"{repo_id}-c{new_version}"
                timestamp = f"2026-12-09T16:{new_version:02d}:00Z"

                new_snapshot_files = tuple(
                    sorted(
                        (
                            fc.after
                            for fc in preview.files
                            if fc.status in ("ADDED", "MODIFIED", "UNCHANGED")
                            and fc.after is not None
                        ),
                        key=lambda sf: sf.relative_path,
                    )
                )
                detail_changes = tuple(
                    fc
                    for fc in preview.files
                    if fc.status in ("ADDED", "MODIFIED", "DELETED")
                )
                new_commit = CommitRecord(
                    repo_id=repo_id,
                    commit_id=new_commit_id,
                    parent_commit_id=repo.project.head_commit_id,
                    version_number=new_version,
                    message=clean_message,
                    created_at=timestamp,
                    file_count=len(new_snapshot_files),
                    changes=s,
                )
                repo.commits.insert(0, new_commit)
                repo.details[new_commit_id] = CommitDetail(
                    commit=new_commit, file_changes=detail_changes
                )
                repo.snapshots[new_commit_id] = new_snapshot_files
                repo.project = replace(
                    repo.project,
                    head_commit_id=new_commit_id,
                    version_number=new_version,
                    file_count=len(new_snapshot_files),
                    last_commit_at=timestamp,
                )
                # Clear custom scan override if it was a one-shot change, or keep tests in control
                return new_commit
        finally:
            with self._lock:
                self._committing_repos.discard(repo_id)

    # ---------------------------------------- Deferred P6.4+ operations

    def preview_rebind(
        self, repo_id: str, new_root_path: Path, task: TaskContext,
    ) -> ChangePreview:
        if (
            not isinstance(repo_id, str)
            or not repo_id.strip()
            or not isinstance(new_root_path, Path)
            or not new_root_path.is_absolute()
        ):
            raise VersionControlError("INVALID_ARGUMENT", "候选工程根目录必须是有效的绝对路径。")
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "重新绑定预览已取消。")

        norm_new = str(new_root_path).replace("\\", "/").rstrip("/").lower()
        with self._lock:
            err = self.rebind_preview_error_once.pop(repo_id, None) or self.rebind_preview_error
            if err is not None:
                raise err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            norm_cur = str(repo.project.root_path).replace("\\", "/").rstrip("/").lower()
            if repo.project.workspace_status == "AVAILABLE" and norm_new == norm_cur:
                raise VersionControlError(
                    "INVALID_ARGUMENT", "候选目录与当前在线工程目录相同，请选择新目录。"
                )
            for other_id, other in self._repos.items():
                if other_id != repo_id:
                    other_norm = str(other.project.root_path).replace("\\", "/").rstrip("/").lower()
                    if other_norm == norm_new:
                        raise VersionControlError(
                            "ROOT_ALREADY_BOUND", "该目录已绑定给其他工程，请选择其他目录。"
                        )
            start_config_rev = repo.config_revision
            start_head = repo.project.head_commit_id

        task.report_progress(
            TaskProgress(phase="正在扫描候选目录", completed=0, total=None, unit="files")
        )
        gate = self.rebind_preview_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "重新绑定预览已取消。")

        with self._lock:
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            if (
                repo.config_revision != start_config_rev
                or repo.project.head_commit_id != start_head
            ):
                raise VersionControlError(
                    "SCAN_INCOMPLETE", "扫描候选目录期间工程状态发生变化，请重新扫描。"
                )
            self._token_seq += 1
            token = f"mock-rebind-token-{repo_id}-{repo.config_revision}-{self._token_seq}"
            custom = self.custom_rebind_files.get(repo_id)
            if custom is not None:
                files = tuple(sorted(custom, key=lambda fc: fc.relative_path))
            else:
                head_snaps = repo.snapshots.get(repo.project.head_commit_id, ())
                files = tuple(
                    FileChange(sf.relative_path, "UNCHANGED", sf, sf, None)
                    for sf in sorted(head_snaps, key=lambda s: s.relative_path)
                )
            summary = _summarize_changes(files)
            preview = ChangePreview(
                repo_id=repo_id,
                base_commit_id=repo.project.head_commit_id,
                root_path=new_root_path,
                kind="rebind",
                token=token,
                summary=summary,
                files=files,
            )
            self._latest_rebind_previews[repo_id] = (preview, repo.config_revision)
            return preview

    def confirm_rebind(
        self, repo_id: str, preview_token: str, task: TaskContext,
    ) -> ProjectRecord:
        if (
            not isinstance(repo_id, str)
            or not repo_id.strip()
            or not isinstance(preview_token, str)
            or not preview_token.strip()
        ):
            raise VersionControlError("INVALID_ARGUMENT", "缺少有效的重新绑定确认令牌。")

        with self._lock:
            self.rebind_confirm_calls.append((repo_id, preview_token))
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            pre_err = self.rebind_confirm_error_once.get(repo_id)
            if pre_err is not None and pre_err.code in ("INVALID_ARGUMENT", "REPOSITORY_BUSY"):
                self.rebind_confirm_error_once.pop(repo_id, None)
                raise pre_err
            if (
                repo_id in self._scanning_repos
                or repo_id in self._committing_repos
                or repo_id in self._rebinding_repos
            ):
                raise VersionControlError(
                    "REPOSITORY_BUSY", "该工程已有正在进行的任务，请稍后重试。"
                )
            latest = self._latest_rebind_previews.get(repo_id)
            if (
                latest is None
                or latest[0].token != preview_token
                or latest[0].kind != "rebind"
                or latest[0].base_commit_id != repo.project.head_commit_id
                or latest[1] != repo.config_revision
            ):
                raise VersionControlError(
                    "STALE_PREVIEW", "重新绑定预览已过期，请重新扫描候选目录。"
                )
            preview, _rev = self._latest_rebind_previews.pop(repo_id)
            self._rebinding_repos.add(repo_id)

        try:
            with self._lock:
                post_err = (
                    self.rebind_confirm_error_once.pop(repo_id, None)
                    or self.rebind_confirm_error
                )
            if post_err is not None:
                raise post_err

            task.report_progress(
                TaskProgress(phase="正在复验候选目录并更新绑定", completed=0, total=None, unit="files")
            )
            gate = self.rebind_confirm_gates.get(repo_id)
            if gate is not None:
                started, release = gate
                started.set()
                release.wait(timeout=5.0)
            if task.is_cancelled():
                raise VersionControlError("CANCELLED", "重新绑定已取消。")

            pub_gate = self.rebind_publish_gates.get(repo_id)
            if pub_gate is not None:
                pub_started, pub_release = pub_gate
                pub_started.set()
                pub_release.wait(timeout=5.0)

            norm_new = str(preview.root_path).replace("\\", "/").rstrip("/").lower()
            with self._lock:
                repo = self._repos.get(repo_id)
                if repo is None:
                    raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
                for other_id, other in self._repos.items():
                    if other_id != repo_id:
                        other_norm = (
                            str(other.project.root_path).replace("\\", "/").rstrip("/").lower()
                        )
                        if other_norm == norm_new:
                            raise VersionControlError(
                                "ROOT_ALREADY_BOUND", "该目录已绑定给其他工程。"
                            )
                updated = replace(
                    repo.project,
                    root_path=preview.root_path,
                    workspace_status="AVAILABLE",
                )
                repo.project = updated
                self._latest_previews.pop(repo_id, None)
                return updated
        finally:
            with self._lock:
                self._rebinding_repos.discard(repo_id)

    def _resolve_mock_fixture_for_path(self, relative_path: str) -> Path | None:
        fixtures_dir = Path(__file__).resolve().parents[4] / "tests" / "fixtures"
        suffix = Path(relative_path).suffix.lower()
        if suffix in (".step", ".stp"):
            candidate = fixtures_dir / "block.step"
            return candidate if candidate.is_file() else None
        if suffix == ".stl":
            candidate = fixtures_dir / "test_sphere.stl"
            return candidate if candidate.is_file() else None
        return None

    def prepare_preview(
        self, repo_id: str, commit_id: str, relative_path: str, task: TaskContext,
    ) -> PreviewSource:
        if (
            not isinstance(repo_id, str)
            or not repo_id.strip()
            or not isinstance(commit_id, str)
            or not commit_id.strip()
            or not isinstance(relative_path, str)
            or not relative_path.strip()
        ):
            raise VersionControlError("INVALID_ARGUMENT", "预览参数无效。")
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "预览准备已取消。")

        key = (repo_id, commit_id, relative_path)
        with self._lock:
            self.prepare_preview_calls.append(key)
            err = self.preview_error_once.pop(key, None) or self.preview_error
            if err is not None:
                raise err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            snaps = repo.snapshots.get(commit_id)
            if snaps is None:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到提交：{commit_id}"
                )
            if not any(sf.relative_path == relative_path for sf in snaps):
                raise VersionControlError(
                    "SNAPSHOT_FILE_NOT_FOUND", f"该提交快照中不存在文件：{relative_path}"
                )

        gate = self.preview_gates.get(key)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "预览准备已取消。")

        suffix = Path(relative_path).suffix.lower()
        if suffix not in (".step", ".stp", ".stl"):
            raise VersionControlError(
                "PREVIEW_UNSUPPORTED", f"当前 CAD 预览器不支持该格式：{suffix or '未知'}"
            )

        fixture = self.preview_fixture_by_key.get(key) or self._resolve_mock_fixture_for_path(
            relative_path
        )
        if fixture is None or not fixture.is_file():
            raise VersionControlError(
                "STORAGE_ERROR", f"无法准备模拟预览样例文件：{relative_path}"
            )

        with self._lock:
            if self._preview_tmp_dir is None:
                self._preview_tmp_dir = Path(tempfile.mkdtemp(prefix="p6-mock-preview-"))
            self._preview_seq += 1
            preview_id = f"mock-preview-{self._preview_seq}"
            temp_file = self._preview_tmp_dir / f"{preview_id}{suffix}"
            shutil.copy2(fixture, temp_file)
            self._active_previews[preview_id] = temp_file

        return PreviewSource(
            preview_id=preview_id,
            repo_id=repo_id,
            commit_id=commit_id,
            relative_path=relative_path,
            local_path=temp_file,
        )

    def release_preview(self, preview_id: str) -> None:
        with self._lock:
            self.released_preview_ids.append(preview_id)
            path = self._active_previews.pop(preview_id, None)
        if path is not None:
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass

    def verify_repository(self, repo_id: str, task: TaskContext) -> VerifyReport:
        if not isinstance(repo_id, str) or not repo_id.strip():
            raise VersionControlError("INVALID_ARGUMENT", "工程标识不能为空。")
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "完整性检查已取消。")

        with self._lock:
            self.verify_calls.append(repo_id)
            err = self.verify_error_once.pop(repo_id, None) or self.verify_error
            if err is not None:
                raise err
            if repo_id not in self._repos:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")

        task.report_progress(
            TaskProgress(phase="正在检查提交关系与快照引用", completed=0, total=None, unit="files")
        )
        gate = self.verify_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "完整性检查已取消。")

        with self._lock:
            issues = self.verify_issues.get(repo_id, ())
        return VerifyReport(repo_id=repo_id, issues=tuple(issues))

    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str, task: TaskContext,
    ) -> tuple[FileChange, ...]:
        if (
            not isinstance(repo_id, str)
            or not repo_id.strip()
            or not isinstance(base_commit_id, str)
            or not base_commit_id.strip()
            or not isinstance(target_commit_id, str)
            or not target_commit_id.strip()
        ):
            raise VersionControlError("INVALID_ARGUMENT", "仓库与版本标识不能为空。")
        if base_commit_id == target_commit_id:
            raise VersionControlError("INVALID_ARGUMENT", "基准版本与目标版本不能相同。")

        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "版本比较已取消。")

        with self._lock:
            self.compare_calls.append((repo_id, base_commit_id, target_commit_id))
            err = self.compare_error_once.pop(repo_id, None) or self.compare_error
            if err is not None:
                raise err

        gate = self.compare_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)

        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "版本比较已取消。")

        with self._lock:
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            if base_commit_id not in repo.snapshots:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到基准提交：{base_commit_id}"
                )
            if target_commit_id not in repo.snapshots:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到目标提交：{target_commit_id}"
                )
            base_map = {sf.relative_path: sf for sf in repo.snapshots[base_commit_id]}
            target_map = {sf.relative_path: sf for sf in repo.snapshots[target_commit_id]}

        changes: list[FileChange] = []
        for path in sorted(set(base_map) | set(target_map)):
            if task.is_cancelled():
                raise VersionControlError("CANCELLED", "版本比较已取消。")
            before = base_map.get(path)
            after = target_map.get(path)
            if before is None and after is not None:
                changes.append(FileChange(path, "ADDED", None, after, None))
            elif before is not None and after is None:
                changes.append(FileChange(path, "DELETED", before, None, None))
            elif before is not None and after is not None and before.sha256 != after.sha256:
                changes.append(FileChange(path, "MODIFIED", before, after, None))

        return tuple(changes)

    def export_version(
        self, repo_id: str, commit_id: str, target_dir: Path, task: TaskContext,
    ) -> ExportResult:
        if (
            not isinstance(repo_id, str)
            or not repo_id.strip()
            or not isinstance(commit_id, str)
            or not commit_id.strip()
            or not isinstance(target_dir, Path)
            or not target_dir.is_absolute()
            or not target_dir.name.strip()
        ):
            raise VersionControlError("INVALID_ARGUMENT", "导出参数无效，请检查目标目录。")

        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "导出已取消。")

        norm_target = str(target_dir).replace("\\", "/").rstrip("/").lower()
        with self._lock:
            self.export_calls.append((repo_id, commit_id, target_dir))
            err = self.export_error_once.pop(repo_id, None) or self.export_error
            if err is not None:
                raise err
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            if commit_id not in repo.snapshots:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到提交：{commit_id}"
                )
            if norm_target in self.exported_targets or target_dir.exists():
                raise VersionControlError(
                    "EXPORT_CONFLICT", "目标目录已存在，请修改新目录名或选择其他位置。"
                )
            snap_files = repo.snapshots[commit_id]

        steps = self.export_progress_steps
        if steps is None:
            total = len(snap_files)
            steps = [
                TaskProgress(phase="正在校验目标与历史快照", completed=0, total=None, unit="files"),
                TaskProgress(phase="正在导出历史文件", completed=total, total=total, unit="files"),
            ]

        for step in steps:
            if task.is_cancelled():
                raise VersionControlError("CANCELLED", "导出已取消。")
            task.report_progress(step)

        gate = self.export_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)

        if task.is_cancelled():
            raise VersionControlError("CANCELLED", "导出已取消。")

        pub_gate = self.export_publish_gates.get(repo_id)
        if pub_gate is not None:
            pub_started, pub_release = pub_gate
            pub_started.set()
            pub_release.wait(timeout=5.0)

        with self._lock:
            if norm_target in self.exported_targets or target_dir.exists():
                raise VersionControlError(
                    "EXPORT_CONFLICT", "目标目录已被占用，请修改新目录名或选择其他位置。"
                )
            self.exported_targets.add(norm_target)

        bytes_written = sum(sf.size_bytes for sf in snap_files)
        return ExportResult(
            target_dir=target_dir,
            file_count=len(snap_files),
            bytes_written=bytes_written,
        )

    def export_files(
        self,
        repo_id: str,
        commit_id: str,
        relative_paths: Sequence[str],
        target_dir: Path,
        task: TaskContext,
    ) -> ExportResult:
        raise VersionControlError("REPOSITORY_ERROR", "历史文件提取将在后续阶段接入。")
