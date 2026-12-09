"""Unit tests for P6.5 full-version export dialog, controller, and mock service."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

from cad_library.ui.version_control import (
    MockVersionControlService,
    VersionControlWorkspace,
)
from cad_library.ui.version_control.dialogs import ExportVersionDialog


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


def test_export_version_success_and_empty_snapshot(
    qapp: QApplication, tmp_path: Path
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [3, 2, 1])

        # Open export dialog from history card signal
        tree.request_export("eng-c2")
        dlg = workspace._export_dialog
        assert isinstance(dlg, ExportVersionDialog)
        assert dlg.state == "form"
        assert dlg.folder_name == "发动机装配-V2"
        assert dlg.is_export_enabled is False  # Parent dir not selected yet

        parent_dir = tmp_path / "exports"
        parent_dir.mkdir()
        dlg.set_parent_dir(parent_dir)
        assert dlg.is_export_enabled is True
        assert dlg.target_dir == parent_dir / "发动机装配-V2"

        dlg.trigger_export()
        _pump_until(lambda: dlg.state == "success")

        assert dlg.last_result is not None
        assert dlg.last_result.target_dir == parent_dir / "发动机装配-V2"
        assert dlg.last_result.file_count == 3
        assert dlg.last_result.bytes_written > 0
        assert "3 个文件" in dlg.result_summary_text
        assert str(parent_dir / "发动机装配-V2") in dlg.result_summary_text
        dlg.close()

        # Empty snapshot export (repo-gripper V1)
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [2, 1]
        )
        workspace.project_page.history_tree.request_export("grip-c1")
        dlg_empty = workspace._export_dialog
        assert isinstance(dlg_empty, ExportVersionDialog)
        dlg_empty.set_parent_dir(parent_dir)
        dlg_empty.trigger_export()
        _pump_until(lambda: dlg_empty.state == "success")

        assert dlg_empty.last_result is not None
        assert dlg_empty.last_result.file_count == 0
        assert dlg_empty.last_result.bytes_written == 0
        assert "0 个文件" in dlg_empty.result_summary_text
        dlg_empty.close()
    finally:
        _shutdown_workspace(workspace)


def test_export_conflict_preserves_form_and_allows_rename_retry(
    qapp: QApplication, tmp_path: Path
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )

        parent_dir = tmp_path / "exports"
        parent_dir.mkdir()
        existing = parent_dir / "发动机装配-V2"
        existing.mkdir()

        dlg = workspace.open_export_dialog(
            "repo-engine",
            "eng-c2",
            2,
            directory_picker=lambda _w, _t: str(parent_dir),
        )
        assert isinstance(dlg, ExportVersionDialog)
        dlg._on_browse_clicked()
        assert dlg.parent_dir == str(parent_dir)

        # First attempt hits existing directory -> EXPORT_CONFLICT
        dlg.trigger_export()
        _pump_until(
            lambda: dlg.state == "form" and dlg.last_error_code == "EXPORT_CONFLICT"
        )
        assert dlg.parent_dir == str(parent_dir)
        assert dlg.folder_name == "发动机装配-V2"
        assert "已存在" in dlg.feedback_text

        # Rename folder and retry -> succeeds
        dlg.set_folder_name("发动机装配-V2-新副本")
        dlg.trigger_export()
        _pump_until(lambda: dlg.state == "success")
        assert dlg.last_result is not None
        assert dlg.last_result.target_dir == parent_dir / "发动机装配-V2-新副本"
        dlg.close()
    finally:
        _shutdown_workspace(workspace)


def test_export_cancel_before_and_after_publish_and_shutdown_drain(
    qapp: QApplication, tmp_path: Path
) -> None:
    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.export_gates["repo-engine"] = (started, release)

    workspace = VersionControlWorkspace(service)
    parent_dir = tmp_path / "exports"
    parent_dir.mkdir()

    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )
        workspace.project_page.history_tree.request_export("eng-c2")
        dlg = workspace._export_dialog
        assert isinstance(dlg, ExportVersionDialog)
        dlg.set_parent_dir(parent_dir)

        # Cancel before publish -> returns to form with inputs preserved
        dlg.trigger_export()
        assert started.wait(timeout=5.0)
        dlg.trigger_cancel()
        assert dlg.state == "cancelling"
        release.set()
        _pump_until(lambda: dlg.state == "form" and "已取消" in dlg.feedback_text)
        assert dlg.parent_dir == str(parent_dir)
        assert dlg.folder_name == "发动机装配-V2"

        # Cancel during publish -> real success wins
        service.export_gates.clear()
        pub_started = threading.Event()
        pub_release = threading.Event()
        service.export_publish_gates["repo-engine"] = (pub_started, pub_release)

        dlg.trigger_export()
        assert pub_started.wait(timeout=5.0)
        dlg.trigger_cancel()
        pub_release.set()
        _pump_until(lambda: dlg.state == "success")
        assert dlg.last_result is not None
        dlg.close()

        # Shutdown drains in-flight export cleanly
        service.export_publish_gates.clear()
        sd_started = threading.Event()
        sd_release = threading.Event()
        service.export_gates["repo-engine"] = (sd_started, sd_release)

        workspace.project_page.history_tree.request_export("eng-c1")
        dlg2 = workspace._export_dialog
        assert isinstance(dlg2, ExportVersionDialog)
        dlg2.set_parent_dir(parent_dir)
        dlg2.trigger_export()
        assert sd_started.wait(timeout=5.0)

        workspace.begin_shutdown()
        assert workspace.is_shutdown is False
        sd_release.set()
        _pump_until(lambda: workspace.is_shutdown)
    finally:
        release.set()
        if not workspace.is_shutdown:
            _shutdown_workspace(workspace)


def test_offline_project_can_export_historical_version(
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

        parent_dir = tmp_path / "offline_exports"
        parent_dir.mkdir()
        workspace.project_page.history_tree.request_export("gb-c2")
        dlg = workspace._export_dialog
        assert isinstance(dlg, ExportVersionDialog)
        dlg.set_parent_dir(parent_dir)
        dlg.trigger_export()
        _pump_until(lambda: dlg.state == "success")

        assert dlg.last_result is not None
        assert dlg.last_result.file_count == 3
        assert dlg.last_result.target_dir == parent_dir / "减速器箱体-V2"
        dlg.close()
    finally:
        _shutdown_workspace(workspace)
