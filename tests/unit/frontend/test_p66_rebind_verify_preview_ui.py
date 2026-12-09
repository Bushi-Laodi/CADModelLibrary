"""Unit tests for P6.6 rebind, repository verification, and historical 3D CAD preview."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.contracts import VerificationIssue
from cad_library.core.cad import CadLoader
from cad_library.exceptions import VersionControlError
from cad_library.ui.version_control import (
    MockVersionControlService,
    VersionControlWorkspace,
)
from cad_library.ui.version_control.dialogs import (
    RebindProjectDialog,
    SnapshotDialog,
    VerifyRepositoryDialog,
)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    assert isinstance(app, QApplication)
    return app


def _pump_until(predicate: Any, timeout_ms: int = 10000) -> None:
    loop = QEventLoop()
    heartbeat = QTimer()
    heartbeat.setInterval(10)

    def _on_tick() -> None:
        if predicate():
            loop.quit()

    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    heartbeat.timeout.connect(_on_tick)
    heartbeat.start()
    timeout.start(timeout_ms)
    try:
        if not predicate():
            loop.exec()
    finally:
        heartbeat.stop()
        timeout.stop()

    if not predicate():
        raise TimeoutError(f"Condition not met within {timeout_ms}ms.")


def _shutdown_workspace(workspace: VersionControlWorkspace) -> None:
    workspace.begin_shutdown()
    _pump_until(lambda: workspace.is_shutdown)


def test_rebind_offline_project_success_stale_conflict_and_cancel(
    qapp: QApplication, tmp_path: Path
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.workspace_status == "UNAVAILABLE"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )
        assert workspace.project_page.is_rebind_enabled is True
        orig_head = workspace.project_page.project.head_commit_id
        orig_root = workspace.project_page.project.root_path

        moved_dir = tmp_path / "GearboxMoved"
        moved_dir.mkdir()

        # 1. Bound-to-other-project conflict keeps original binding
        dlg = workspace.open_rebind_dialog(
            directory_picker=lambda _w, _t: str(moved_dir)
        )
        assert isinstance(dlg, RebindProjectDialog)
        dlg.set_candidate_path(Path("D:/CADProjects/EngineAssembly"))
        dlg.trigger_preview()
        _pump_until(
            lambda: dlg.state == "select" and dlg.last_error_code == "ROOT_ALREADY_BOUND"
        )
        assert service.get_project("repo-gearbox").root_path == orig_root

        # 2. Preview moved dir (zero diff is confirmable!), then simulate STALE_PREVIEW
        dlg.set_candidate_path(moved_dir)
        dlg.trigger_preview()
        _pump_until(lambda: dlg.state == "preview")
        assert dlg.is_confirm_enabled is True
        assert dlg.summary_texts() == ("新增 0", "修改 0", "删除 0", "未变化 3")

        service.rebind_confirm_error_once["repo-gearbox"] = VersionControlError(
            "STALE_PREVIEW", "候选目录已变化，请重新扫描。"
        )
        dlg.trigger_confirm()
        _pump_until(
            lambda: dlg.state == "select" and dlg.last_error_code == "STALE_PREVIEW"
        )
        assert service.get_project("repo-gearbox").root_path == orig_root

        # 3. Cancel before confirm publish keeps original binding
        started = threading.Event()
        release = threading.Event()
        service.rebind_confirm_gates["repo-gearbox"] = (started, release)

        dlg.trigger_preview()
        _pump_until(lambda: dlg.state == "preview")
        dlg.trigger_confirm()
        assert started.wait(timeout=5.0)
        dlg.trigger_cancel()
        release.set()
        _pump_until(lambda: dlg.state == "select")
        assert service.get_project("repo-gearbox").root_path == orig_root

        # 4. Successful rebind updates root_path and restores AVAILABLE while keeping HEAD & history
        service.rebind_confirm_gates.clear()
        dlg.trigger_preview()
        _pump_until(lambda: dlg.state == "preview")
        dlg.trigger_confirm()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.workspace_status == "AVAILABLE"
            and workspace.project_page.project.root_path == moved_dir
        )
        assert workspace.project_page.project.repo_id == "repo-gearbox"
        assert workspace.project_page.project.head_commit_id == orig_head
        assert workspace.project_page.history_tree.commit_versions() == [2, 1]
    finally:
        _shutdown_workspace(workspace)


def test_verify_repository_passed_issues_cancel_and_error(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        # Offline project can still run integrity check
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.is_verify_enabled is True
        )

        # 1. Healthy repository -> passed
        dlg = workspace.open_verify_dialog()
        assert isinstance(dlg, VerifyRepositoryDialog)
        _pump_until(lambda: dlg.state == "passed")
        assert dlg.issues == ()
        dlg.close()

        # 2. Missing object & corrupted hash -> issues listed
        service.verify_issues["repo-gearbox"] = (
            VerificationIssue(
                code="MISSING_OBJECT",
                message="历史对象文件缺失",
                commit_id="gb-c1",
                relative_path="Assembly/Gearbox.step",
                object_hash="a" * 64,
            ),
            VerificationIssue(
                code="HASH_MISMATCH",
                message="对象内容哈希不匹配",
                commit_id="gb-c2",
                relative_path="Housing/MainBody.step",
                object_hash="b" * 64,
            ),
        )
        dlg2 = workspace.open_verify_dialog()
        assert isinstance(dlg2, VerifyRepositoryDialog)
        _pump_until(lambda: dlg2.state == "issues")
        assert len(dlg2.issues) == 2
        dlg2.close()

        # 3. Cancelled verification must NOT show passed
        started = threading.Event()
        release = threading.Event()
        service.verify_gates["repo-gearbox"] = (started, release)
        dlg3 = workspace.open_verify_dialog()
        assert isinstance(dlg3, VerifyRepositoryDialog)
        assert started.wait(timeout=5.0)
        dlg3.trigger_cancel()
        release.set()
        _pump_until(lambda: dlg3.state == "cancelled")
        dlg3.close()

        # 4. Failed verification shows error, never passed
        service.verify_gates.clear()
        service.verify_error_once["repo-gearbox"] = VersionControlError(
            "REPOSITORY_ERROR", "数据库读取失败"
        )
        dlg4 = workspace.open_verify_dialog()
        assert isinstance(dlg4, VerifyRepositoryDialog)
        _pump_until(lambda: dlg4.state == "error")
        assert "数据库读取失败" in dlg4.error_message
        dlg4.close()
    finally:
        _shutdown_workspace(workspace)


def test_historical_3d_preview_step_stl_offline_snapshot_and_reset_camera(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        # Offline repo-gearbox can preview STEP from SnapshotDialog
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.workspace_status == "UNAVAILABLE"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )

        workspace.project_page.history_tree.request_snapshot("gb-c2")
        snap_dlg = workspace._snapshot_dialog
        assert isinstance(snap_dlg, SnapshotDialog)
        _pump_until(lambda: snap_dlg.state == "ready")

        # Click Assembly/Gearbox.step (row 0) inside SnapshotDialog
        snap_dlg.select_file_row(0)
        preview = workspace.project_page.preview_panel
        _pump_until(lambda: preview.state == "showing")
        assert preview.has_model() is True
        assert preview.selected_path == "Assembly/Gearbox.step"
        assert preview.source_version_label == "来源 V2"
        assert preview.is_reset_camera_enabled is True
        preview.reset_camera()
        snap_dlg.close()

        # Switch to repo-engine and preview STL (deleted item in V3 -> parent V2)
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )
        workspace.project_page.history_tree.file_selected.emit(
            "repo-engine",
            "eng-c2",
            "来源 V2",
            "Parts/ConnectingRod.stl",
            "DELETED",
        )
        _pump_until(
            lambda: preview.state == "showing"
            and preview.selected_path == "Parts/ConnectingRod.stl"
        )
        assert preview.source_version_label == "来源 V2"
        assert preview.has_model() is True
        # All prepared previews have already been released after reading
        assert len(service.released_preview_ids) == len(service.prepare_preview_calls)
        assert len(service._active_previews) == 0
    finally:
        _shutdown_workspace(workspace)


def test_rapid_preview_switching_keeps_temp_file_until_read_finished_and_shows_only_latest(
    qapp: QApplication,
) -> None:
    """Block V1 inside CadLoader; switch V1 -> V2 -> V3; only V3 displays, all released."""
    real_loader = CadLoader()
    v1_parsing_started = threading.Event()
    v1_parsing_release = threading.Event()
    v1_file_existed_before_release = False

    class _ControlledLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            nonlocal v1_file_existed_before_release
            if source.name == "mock-preview-1.step":
                v1_parsing_started.set()
                v1_parsing_release.wait(timeout=5.0)
                v1_file_existed_before_release = source.exists()
            return real_loader.load_polydata(source)

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    preview = workspace.project_page.preview_panel
    preview.set_loader(_ControlledLoader())

    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )

        # 1. Start V1 (Assembly/Engine.step) -> blocks inside CadLoader.load_polydata
        preview.load_historical_file(
            "repo-engine", "eng-c1", "Assembly/Engine.step", "来源 V1", "ADDED"
        )
        assert v1_parsing_started.wait(timeout=5.0)
        # While V1 is still being read by CadLoader, its temp file must NOT be released yet
        assert "mock-preview-1" not in service.released_preview_ids

        # 2. Rapidly switch to V2 (Parts/ConnectingRod.stl) then V3 (Parts/Piston.step)
        preview.load_historical_file(
            "repo-engine", "eng-c2", "Parts/ConnectingRod.stl", "来源 V2", "ADDED"
        )
        preview.load_historical_file(
            "repo-engine", "eng-c3", "Parts/Piston.step", "来源 V3", "UNCHANGED"
        )

        # Wait for V3 to display
        _pump_until(
            lambda: preview.state == "showing"
            and preview.selected_path == "Parts/Piston.step"
            and preview.source_version_label == "来源 V3"
        )

        # Now let V1 finish parsing -> its temp file was still readable, then released!
        v1_parsing_release.set()
        _pump_until(lambda: len(preview._active_tasks) == 0)
        qapp.processEvents()

        assert len(preview._cancel_events) == 0
        assert v1_file_existed_before_release is True
        assert "mock-preview-1" in service.released_preview_ids
        assert len(service._active_previews) == 0

        # Panel must still show V3, NOT overwritten by late V1
        assert preview.selected_path == "Parts/Piston.step"
        assert preview.source_version_label == "来源 V3"
        assert preview.has_model() is True
    finally:
        v1_parsing_release.set()
        _shutdown_workspace(workspace)
