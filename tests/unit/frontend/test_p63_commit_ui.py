"""Unit tests for P6.3 commit workflow, separated refresh feedback, and snapshot dialog."""

from __future__ import annotations

import sys
import threading
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

from cad_library.contracts import FileChange, SnapshotFile
from cad_library.exceptions import VersionControlError
from cad_library.ui.version_control import (
    MockVersionControlService,
    VersionControlWorkspace,
)
from cad_library.ui.version_control.dialogs import ScanChangesDialog, SnapshotDialog


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    assert isinstance(app, QApplication)
    return app


def _pump_until(predicate: Any, timeout_ms: int = 8000) -> None:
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


def _open_engine_and_scan(
    workspace: VersionControlWorkspace,
) -> ScanChangesDialog:
    workspace.open_project("repo-engine")
    _pump_until(
        lambda: workspace.project_page.project is not None
        and workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
    )
    dialog = workspace.open_scan_dialog()
    assert dialog is not None
    _pump_until(lambda: dialog.state == "result")
    return dialog


def test_commit_validation_success_and_history_refresh(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)

        # Empty / whitespace / NUL message keeps commit button disabled
        assert dialog.is_commit_enabled is False
        dialog.set_commit_message("   ")
        assert dialog.is_commit_enabled is False
        dialog.set_commit_message("bad\x00msg")
        assert dialog.is_commit_enabled is False

        # Valid message enables commit
        dialog.set_commit_message("  新增气门零件并更新活塞  ")
        assert dialog.is_commit_enabled is True

        dialog.trigger_commit()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.version_number == 4
            and workspace.project_page.history_tree.commit_versions() == [4, 3, 2, 1]
        )

        # Called exactly once with trimmed message
        assert len(service.commit_calls) == 1
        assert service.commit_calls[0][0] == "repo-engine"
        assert service.commit_calls[0][2] == "新增气门零件并更新活塞"
        assert "V4 已提交" in workspace.footer_text
        assert dialog.isVisible() is False
    finally:
        _shutdown_workspace(workspace)


def test_zero_diff_disables_commit_and_all_deleted_allows_empty_snapshot(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    unchanged = SnapshotFile("Assembly/Engine.step", "a" * 64, 1024)
    service.custom_scan_files["repo-engine"] = (
        FileChange("Assembly/Engine.step", "UNCHANGED", unchanged, unchanged, None),
    )

    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        assert dialog.is_zero_diff_visible is True
        dialog.set_commit_message("尝试零差异提交")
        assert dialog.is_commit_enabled is False
        dialog.close()

        # Now simulate deleting all files -> allowed to produce a valid empty snapshot
        service.custom_scan_files["repo-engine"] = (
            FileChange(
                "Assembly/Engine.step",
                "DELETED",
                unchanged,
                None,
                "MISSING_FROM_WORKSPACE",
            ),
        )
        dialog2 = workspace.open_scan_dialog()
        assert dialog2 is not None
        _pump_until(lambda: dialog2.state == "result")
        dialog2.set_commit_message("清空全部受管文件")
        assert dialog2.is_commit_enabled is True

        dialog2.trigger_commit()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.version_number == 4
            and workspace.project_page.project.file_count == 0
        )
        assert service.get_snapshot_files("repo-engine", "repo-engine-c4") == ()
    finally:
        _shutdown_workspace(workspace)


def test_stale_preview_preserves_message_and_requires_manual_rescan(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    service.commit_error_once["repo-engine"] = VersionControlError(
        "STALE_PREVIEW", "工作区内容已变更，扫描结果已过期。"
    )
    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        dialog.set_commit_message("保留这段备注用于重扫")
        assert dialog.is_commit_enabled is True

        dialog.trigger_commit()
        _pump_until(lambda: dialog.state == "stale")

        # Old preview cleared, commit disabled, message preserved, no automatic rescan
        assert dialog.preview is None
        assert dialog.is_commit_enabled is False
        assert dialog.preserved_message == "保留这段备注用于重扫"
        assert len(service.scan_calls) == 1

        # User manually clicks rescan -> message is restored and ready for confirmation
        dialog.trigger_rescan()
        _pump_until(lambda: dialog.state == "result")
        assert len(service.scan_calls) == 2
        assert dialog.commit_message == "保留这段备注用于重扫"
        assert dialog.is_commit_enabled is True

        # Second commit succeeds
        dialog.trigger_commit()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.version_number == 4
        )
        assert len(service.commit_calls) == 2
    finally:
        _shutdown_workspace(workspace)


def test_busy_and_invalid_argument_preserve_preview_for_retry(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    service.commit_error_once["repo-engine"] = VersionControlError(
        "REPOSITORY_BUSY", "仓库正在执行其他任务，请稍后重试。"
    )
    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        orig_token = dialog.preview.token if dialog.preview is not None else ""
        dialog.set_commit_message("忙碌后重试提交")

        dialog.trigger_commit()
        _pump_until(
            lambda: dialog.state == "result" and "请稍后重试" in dialog.commit_feedback_text
        )

        # Preview & token preserved; can submit again directly without rescanning
        assert dialog.preview is not None
        assert dialog.preview.token == orig_token
        assert dialog.commit_message == "忙碌后重试提交"
        assert dialog.is_commit_enabled is True
        assert len(service.scan_calls) == 1

        dialog.trigger_commit()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.version_number == 4
        )
        assert len(service.scan_calls) == 1
        assert len(service.commit_calls) == 2
    finally:
        _shutdown_workspace(workspace)


def test_same_repo_busy_mutex_and_cancel_before_and_after_publish(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.commit_gates["repo-engine"] = (started, release)

    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        dialog.set_commit_message("将被取消的提交")
        dialog.trigger_commit()
        assert started.wait(timeout=5.0)

        # While committing, same-repo scan / config / duplicate commit are blocked
        assert workspace.controller is not None
        assert workspace.controller.is_repo_busy("repo-engine") is True
        assert workspace.controller.scan_changes("repo-engine") is None
        assert workspace.controller.update_file_types("repo-engine", ("step",)) is None
        assert workspace.controller.commit_version("repo-engine", "tok", "dup") is None

        # Cancel before publish cutoff -> CANCELLED, HEAD stays at V3
        dialog.trigger_cancel()
        assert dialog.state == "cancelling"
        release.set()
        _pump_until(lambda: dialog.state == "cancelled")
        assert dialog.preview is None
        assert dialog.preserved_message == "将被取消的提交"
        assert service.get_project("repo-engine").version_number == 3

        # Now test cancel AFTER publish begins -> real success must NOT be overwritten
        service.commit_gates.clear()
        pub_started = threading.Event()
        pub_release = threading.Event()
        service.commit_publish_gates["repo-engine"] = (pub_started, pub_release)

        dialog.trigger_rescan()
        _pump_until(lambda: dialog.state == "result")
        dialog.trigger_commit()
        assert pub_started.wait(timeout=5.0)

        dialog.trigger_cancel()
        pub_release.set()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.version_number == 4
        )
        assert "V4 已提交" in workspace.footer_text
    finally:
        release.set()
        _shutdown_workspace(workspace)


def test_leaving_project_during_commit_does_not_pull_user_back(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    pub_started = threading.Event()
    pub_release = threading.Event()
    service.commit_publish_gates["repo-engine"] = (pub_started, pub_release)

    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        dialog.set_commit_message("切换页面后完成发布")
        dialog.trigger_commit()
        assert pub_started.wait(timeout=5.0)

        # User switches to another project while commit is publishing
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gripper"
        )

        # Allow commit on repo-engine to finish
        pub_release.set()
        _pump_until(lambda: service.get_project("repo-engine").version_number == 4)
        _pump_until(
            lambda: workspace.controller is not None
            and len(workspace.controller._active_jobs) == 0
        )
        qapp.processEvents()

        # User stays on repo-gripper (NOT pulled back to repo-engine)
        assert workspace.current_view == "project"
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.repo_id == "repo-gripper"

        # Visiting repo-engine next time shows V4
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
            and workspace.project_page.project.version_number == 4
        )
    finally:
        pub_release.set()
        _shutdown_workspace(workspace)


def test_commit_succeeded_but_refresh_failed_separates_feedback_and_retry_is_read_only(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        dialog.set_commit_message("提交成功但刷新失败测试")

        # Inject one-shot refresh failure right after commit succeeds
        service.fail_history_once["repo-engine"] = VersionControlError(
            "REPOSITORY_ERROR", "历史读取临时失败"
        )
        dialog.trigger_commit()
        _pump_until(
            lambda: "V4 已提交" in workspace.footer_text
            and "历史刷新失败" in workspace.footer_text
        )
        assert len(service.commit_calls) == 1

        # Clicking retry only executes read-only refresh (NEVER calls commit again)
        workspace.project_page.trigger_refresh_retry()
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [4, 3, 2, 1]
        )
        assert len(service.commit_calls) == 1
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.version_number == 4
    finally:
        _shutdown_workspace(workspace)


def test_shutdown_drains_in_flight_commit(qapp: QApplication) -> None:
    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.commit_gates["repo-engine"] = (started, release)

    workspace = VersionControlWorkspace(service)
    dialog = _open_engine_and_scan(workspace)
    dialog.set_commit_message("退出排空测试")
    dialog.trigger_commit()
    assert started.wait(timeout=5.0)

    workspace.begin_shutdown()
    assert workspace.is_shutdown is False
    release.set()
    _pump_until(lambda: workspace.is_shutdown)
    assert workspace.controller is not None
    assert len(workspace.controller._active_jobs) == 0


def test_snapshot_dialog_normal_empty_offline_and_retry(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        # 1. Normal commit snapshot (repo-engine V2)
        workspace.open_project("repo-engine")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [3, 2, 1])

        tree.request_snapshot("eng-c2")
        snap_dialog = workspace._snapshot_dialog
        assert isinstance(snap_dialog, SnapshotDialog)
        _pump_until(lambda: snap_dialog.state == "ready")
        rows = snap_dialog.table_rows()
        assert [r[0] for r in rows] == [
            "Assembly/Engine.step",
            "Parts/ConnectingRod.stl",
            "Parts/Piston.step",
        ]
        assert all(r[1] for r in rows)
        snap_dialog.close()

        # 2. Empty snapshot (repo-gripper V1)
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [2, 1]
        )
        workspace.project_page.history_tree.request_snapshot("grip-c1")
        snap_empty = workspace._snapshot_dialog
        assert isinstance(snap_empty, SnapshotDialog)
        _pump_until(lambda: snap_empty.state == "empty")
        assert snap_empty.empty_text == "此版本无文件"
        snap_empty.close()

        # 3. Offline project snapshot + error retry (repo-gearbox V2)
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.workspace_status == "UNAVAILABLE"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )
        service.fail_snapshot_once[("repo-gearbox", "gb-c2")] = VersionControlError(
            "REPOSITORY_ERROR", "快照临时读取失败"
        )
        workspace.project_page.history_tree.request_snapshot("gb-c2")
        snap_off = workspace._snapshot_dialog
        assert isinstance(snap_off, SnapshotDialog)
        _pump_until(lambda: snap_off.state == "error")
        assert "快照临时读取失败" in snap_off.error_message

        snap_off.reload()
        _pump_until(lambda: snap_off.state == "ready")
        assert [r[0] for r in snap_off.table_rows()] == [
            "Assembly/Gearbox.step",
            "Housing/Cover.step",
            "Housing/MainBody.step",
        ]
        snap_off.close()
    finally:
        _shutdown_workspace(workspace)


def test_switching_project_then_commit_failure_closes_old_dialog_without_hanging(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.commit_gates["repo-engine"] = (started, release)

    workspace = VersionControlWorkspace(service)
    try:
        dialog = _open_engine_and_scan(workspace)
        dialog.set_commit_message("切工程后失败不卡弹窗")
        dialog.trigger_commit()
        assert started.wait(timeout=5.0)

        # Switch to another project while repo-engine commit is in flight
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gripper"
        )

        # Release the in-flight commit -> settles as CANCELLED / failure, old dialog closes
        release.set()
        _pump_until(
            lambda: dialog.active_task_id is None
            and not dialog.isVisible()
            and workspace._scan_dialog is None
        )

        # Workspace stays on repo-gripper cleanly
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.repo_id == "repo-gripper"
    finally:
        release.set()
        _shutdown_workspace(workspace)


def test_refreshing_same_project_does_not_stall_in_flight_snapshot_dialog(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    snap_started = threading.Event()
    snap_release = threading.Event()
    service.snapshot_gates[("repo-engine", "eng-c2")] = (snap_started, snap_release)

    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [3, 2, 1])

        tree.request_snapshot("eng-c2")
        snap_dialog = workspace._snapshot_dialog
        assert isinstance(snap_dialog, SnapshotDialog)
        assert snap_dialog.state == "loading"
        assert snap_started.wait(timeout=5.0)

        # Refresh the SAME project while snapshot loading is still in flight
        assert workspace.controller is not None
        seq_before = workspace.controller._project_seq
        workspace.project_page.trigger_refresh_retry()
        assert workspace.controller._project_seq > seq_before

        # Release snapshot worker -> dialog must transition to ready, not stall in loading
        snap_release.set()
        _pump_until(lambda: snap_dialog.state == "ready")
        assert [r[0] for r in snap_dialog.table_rows()] == [
            "Assembly/Engine.step",
            "Parts/ConnectingRod.stl",
            "Parts/Piston.step",
        ]
        snap_dialog.close()
    finally:
        snap_release.set()
        _shutdown_workspace(workspace)


def test_switching_project_during_scan_closes_old_dialog_and_allows_new_scan(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    scan_started = threading.Event()
    scan_release = threading.Event()
    service.scan_gates["repo-engine"] = (scan_started, scan_release)

    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )
        old_dialog = workspace.open_scan_dialog()
        assert old_dialog is not None
        assert scan_started.wait(timeout=5.0)

        # Switch to repo-gripper while repo-engine scan is still running
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gripper"
        )

        # New project can immediately open and finish its own scan dialog
        new_dialog = workspace.open_scan_dialog()
        assert new_dialog is not None
        assert new_dialog is not old_dialog
        assert new_dialog.repo_id == "repo-gripper"
        _pump_until(lambda: new_dialog.state == "result")

        # Release the old repo-engine scan -> old dialog settles and closes cleanly
        scan_release.set()
        _pump_until(
            lambda: old_dialog.active_task_id is None
            and not old_dialog.isVisible()
            and old_dialog not in workspace._closing_scan_dialogs
        )

        # New project's scan dialog remains intact on repo-gripper
        assert new_dialog.state == "result"
        assert new_dialog.isVisible() is True
        assert workspace._scan_dialog is new_dialog
        new_dialog.close()
    finally:
        scan_release.set()
        _shutdown_workspace(workspace)
