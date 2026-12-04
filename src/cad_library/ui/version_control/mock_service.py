"""In-memory mock implementation of contracts.VersionControlPort for P6 UI development.

Strictly conforms to the frozen P6 public contract in ``cad_library.contracts``
and ``cad_library.exceptions``. Never reads or writes P5/P6 SQLite databases or
real user project directories.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Sequence
from dataclasses import dataclass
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


def _mock_sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _snapshot_file(relative_path: str, version_tag: str, size_bytes: int) -> SnapshotFile:
    return SnapshotFile(
        relative_path=relative_path,
        sha256=_mock_sha256(f"{relative_path}@{version_tag}"),
        size_bytes=size_bytes,
    )


@dataclass
class _MockRepoData:
    project: ProjectRecord
    commits: list[CommitRecord]  # Descending by version_number (latest first)
    details: dict[str, CommitDetail]
    snapshots: dict[str, tuple[SnapshotFile, ...]]


def _build_default_repos() -> dict[str, _MockRepoData]:
    """Construct realistic mock repositories covering P6.1 acceptance scenarios.

    Includes:
    1. ``repo-engine`` (AVAILABLE): 3 versions (V1 init, V2 add STL + modify STEP,
       V3 delete STL) with multi-directory paths.
    2. ``repo-gripper`` (AVAILABLE): 2 versions starting with an empty V1 commit
       so empty-commit rendering can be verified alongside normal commits.
    3. ``repo-gearbox`` (UNAVAILABLE): offline workspace whose 2-version history
       remains fully browsable.
    """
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


class MockVersionControlService:
    """Thread-safe in-memory VersionControlPort for P6.1 UI development and testing.

    Provides optional synchronization/failure hooks (``list_projects_error``,
    ``fail_detail_once``, ``history_gates``, ``detail_gates``) so automated UI
    tests can deterministically verify loading states, retries, and stale
    response suppression without sleeping.
    """

    def __init__(self, *, empty: bool = False) -> None:
        self._lock = threading.Lock()
        self._repos: dict[str, _MockRepoData] = {} if empty else _build_default_repos()

        # Deterministic test hooks (never used in production UI flows)
        self.list_projects_error: VersionControlError | None = None
        self.fail_detail_once: dict[tuple[str, str], VersionControlError] = {}
        self.history_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.project_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.detail_gates: dict[tuple[str, str], tuple[threading.Event, threading.Event]] = {}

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
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            return repo.project

    def list_file_types(self) -> tuple[FileType, ...]:
        return _DEFAULT_FILE_TYPES

    def get_history(self, repo_id: str) -> list[CommitRecord]:
        gate = self.history_gates.get(repo_id)
        if gate is not None:
            started, release = gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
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
        with self._lock:
            repo = self._repos.get(repo_id)
            if repo is None:
                raise VersionControlError("PROJECT_NOT_FOUND", f"未找到工程仓库：{repo_id}")
            files = repo.snapshots.get(commit_id)
            if files is None:
                raise VersionControlError(
                    "COMMIT_NOT_FOUND", f"工程 {repo_id} 中未找到提交：{commit_id}"
                )
            return files

    # ---------------------------------------- Deferred P6.2/P6.3/P6.4 operations

    def register_project(
        self, name: str, root_path: Path, file_type_ids: Sequence[str], task: TaskContext,
    ) -> CommitRecord:
        raise VersionControlError("REPOSITORY_ERROR", "新建工程功能将在 P6.2 阶段接入。")

    def update_file_types(self, repo_id: str, file_type_ids: Sequence[str]) -> ProjectRecord:
        raise VersionControlError("REPOSITORY_ERROR", "文件类型配置将在 P6.2 阶段接入。")

    def scan_changes(self, repo_id: str, task: TaskContext) -> ChangePreview:
        raise VersionControlError("REPOSITORY_ERROR", "扫描工作区变化将在 P6.2 阶段接入。")

    def commit(
        self, repo_id: str, preview_token: str, message: str, task: TaskContext,
    ) -> CommitRecord:
        raise VersionControlError("REPOSITORY_ERROR", "工程版本提交将在 P6.2 阶段接入。")

    def preview_rebind(
        self, repo_id: str, new_root_path: Path, task: TaskContext,
    ) -> ChangePreview:
        raise VersionControlError("REPOSITORY_ERROR", "重新绑定目录将在 P6.3 阶段接入。")

    def confirm_rebind(
        self, repo_id: str, preview_token: str, task: TaskContext,
    ) -> ProjectRecord:
        raise VersionControlError("REPOSITORY_ERROR", "确认重新绑定将在 P6.3 阶段接入。")

    def prepare_preview(
        self, repo_id: str, commit_id: str, relative_path: str, task: TaskContext,
    ) -> PreviewSource:
        raise VersionControlError("PREVIEW_UNSUPPORTED", "历史 CAD 三维预览将在 P6.4 阶段接入。")

    def release_preview(self, preview_id: str) -> None:
        return None

    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str, task: TaskContext,
    ) -> tuple[FileChange, ...]:
        raise VersionControlError("REPOSITORY_ERROR", "版本比较功能将在 P6.3 阶段接入。")

    def export_version(
        self, repo_id: str, commit_id: str, target_dir: Path, task: TaskContext,
    ) -> ExportResult:
        raise VersionControlError("REPOSITORY_ERROR", "历史版本导出将在 P6.3 阶段接入。")

    def export_files(
        self,
        repo_id: str,
        commit_id: str,
        relative_paths: Sequence[str],
        target_dir: Path,
        task: TaskContext,
    ) -> ExportResult:
        raise VersionControlError("REPOSITORY_ERROR", "历史文件提取将在 P6.3 阶段接入。")

    def verify_repository(self, repo_id: str, task: TaskContext) -> VerifyReport:
        raise VersionControlError("REPOSITORY_ERROR", "完整性检查将在 P6.3 阶段接入。")
