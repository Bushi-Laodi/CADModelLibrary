"""Unit tests for P6.4 version comparison dialog, controller, and mock service."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

from cad_library.contracts import ChangeSummary, CommitRecord, TaskProgress
from cad_library.exceptions import VersionControlError
from cad_library.ui.version_control import (
    MockVersionControlService,
    VersionControlWorkspace,
)
from cad_library.ui.version_control.dialogs import CompareVersionsDialog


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


def test_compare_default_selection_direction_swap_and_unchanged_omitted(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )
        assert workspace.project_page.is_compare_enabled is True

        dlg = workspace.open_compare_dialog()
        assert isinstance(dlg, CompareVersionsDialog)
        # Default: latest two versions, older (V2) as base, newer (V3) as target
        assert dlg.base_commit_id == "eng-c2"
        assert dlg.target_commit_id == "eng-c3"
        assert dlg.is_compare_enabled is True

        # Select V1 -> V2: ADDED Parts/ConnectingRod.stl, MODIFIED Parts/Piston.step, UNCHANGED omitted
        dlg.select_commits("eng-c1", "eng-c2")
        dlg.trigger_compare()
        _pump_until(lambda: dlg.state == "result")

        assert dlg.summary_texts() == ("新增 1", "修改 1", "删除 0")
        assert dlg.group_paths("ADDED") == ["Parts/ConnectingRod.stl"]
        assert dlg.group_paths("MODIFIED") == ["Parts/Piston.step"]
        assert dlg.group_paths("DELETED") == []
        assert all(fc.removal_reason is None for fc in dlg.changes)
        assert all(fc.status != "UNCHANGED" for fc in dlg.changes)

        # Swap direction (V2 -> V1): ADDED and DELETED swap, MODIFIED swaps before/after
        dlg.swap_direction()
        assert dlg.base_commit_id == "eng-c2"
        assert dlg.target_commit_id == "eng-c1"
        dlg.trigger_compare()
        _pump_until(lambda: dlg.state == "result")

        assert dlg.summary_texts() == ("新增 0", "修改 1", "删除 1")
        assert dlg.group_paths("ADDED") == []
        assert dlg.group_paths("MODIFIED") == ["Parts/Piston.step"]
        assert dlg.group_paths("DELETED") == ["Parts/ConnectingRod.stl"]
        mod = next(fc for fc in dlg.changes if fc.status == "MODIFIED")
        assert mod.before is not None and mod.after is not None
        assert mod.before.sha256 != mod.after.sha256

        # Same version disables Compare button
        dlg.select_commits("eng-c2", "eng-c2")
        assert dlg.is_compare_enabled is False
        dlg.close()
    finally:
        _shutdown_workspace(workspace)


def test_single_version_project_disables_compare_button(
    qapp: QApplication, tmp_path: Path
) -> None:
    service = MockVersionControlService(empty=True)

    class _DummyTask:
        def is_cancelled(self) -> bool:
            return False

        def report_progress(self, _progress: TaskProgress) -> None:
            return None

    root_dir = tmp_path / "single_ver"
    root_dir.mkdir()
    c1 = service.register_project("单版本工程", root_dir, ("step",), _DummyTask())

    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project(c1.repo_id)
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.history_tree.commit_versions() == [1]
        )
        assert workspace.project_page.is_compare_enabled is False
        assert workspace.open_compare_dialog() is None
    finally:
        _shutdown_workspace(workspace)


def test_compare_identical_versions_shows_empty_result_and_cross_repo_rejected(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()

    class _DummyTask:
        def is_cancelled(self) -> bool:
            return False

        def report_progress(self, _progress: TaskProgress) -> None:
            return None

    # Cross-repo commit ID must raise COMMIT_NOT_FOUND
    with pytest.raises(VersionControlError) as exc_info:
        service.compare_versions("repo-engine", "eng-c1", "grip-c1", _DummyTask())
    assert exc_info.value.code == "COMMIT_NOT_FOUND"

    # Create a V4 with identical snapshot content to V3 in mock repo
    repo = service._repos["repo-engine"]
    v4 = CommitRecord(
        repo_id="repo-engine",
        commit_id="eng-c4-same",
        parent_commit_id="eng-c3",
        version_number=4,
        message="与 V3 内容一致的版本",
        created_at="2026-12-09T17:00:00Z",
        file_count=len(repo.snapshots["eng-c3"]),
        changes=ChangeSummary(0, 0, 0, len(repo.snapshots["eng-c3"])),
    )
    repo.commits.insert(0, v4)
    repo.snapshots["eng-c4-same"] = repo.snapshots["eng-c3"]

    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [4, 3, 2, 1]
        )
        dlg = workspace.open_compare_dialog()
        assert isinstance(dlg, CompareVersionsDialog)
        assert dlg.base_commit_id == "eng-c3"
        assert dlg.target_commit_id == "eng-c4-same"

        dlg.trigger_compare()
        _pump_until(lambda: dlg.state == "empty")
        assert dlg.empty_text == "两个版本没有文件变化"
        dlg.close()
    finally:
        _shutdown_workspace(workspace)


def test_offline_project_can_still_compare_versions(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.workspace_status == "UNAVAILABLE"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )
        assert workspace.project_page.is_compare_enabled is True

        dlg = workspace.open_compare_dialog()
        assert isinstance(dlg, CompareVersionsDialog)
        assert dlg.base_commit_id == "gb-c1"
        assert dlg.target_commit_id == "gb-c2"

        dlg.trigger_compare()
        _pump_until(lambda: dlg.state == "result")
        assert dlg.summary_texts() == ("新增 1", "修改 1", "删除 0")
        assert dlg.group_paths("ADDED") == ["Housing/Cover.step"]
        assert dlg.group_paths("MODIFIED") == ["Housing/MainBody.step"]
        dlg.close()
    finally:
        _shutdown_workspace(workspace)


def test_compare_stale_response_filtered_on_selection_change_close_and_switch(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.compare_gates["repo-engine"] = (started, release)

    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.history_tree.commit_versions() == [3, 2, 1]
        )

        # 1. Changing selection while comparing discards the old in-flight response
        dlg = workspace.open_compare_dialog()
        assert isinstance(dlg, CompareVersionsDialog)
        dlg.select_commits("eng-c1", "eng-c2")
        dlg.trigger_compare()
        assert dlg.state == "comparing"
        assert started.wait(timeout=5.0)

        # User changes selection before old request completes
        dlg.select_commits("eng-c2", "eng-c3")
        assert dlg.state == "idle"
        assert dlg.active_task_id is None

        release.set()
        _pump_until(
            lambda: workspace.controller is not None
            and len(workspace.controller._active_jobs) == 0
        )
        qapp.processEvents()
        # Old V1->V2 result must NOT overwrite the idle state after selection change
        assert dlg.state == "idle"
        assert dlg.changes == ()

        # 2. Closing dialog while comparing discards late result without reopening
        started2 = threading.Event()
        release2 = threading.Event()
        service.compare_gates["repo-engine"] = (started2, release2)

        dlg.trigger_compare()
        assert started2.wait(timeout=5.0)
        dlg.close()
        assert workspace._compare_dialog is None

        release2.set()
        _pump_until(
            lambda: workspace.controller is not None
            and len(workspace.controller._active_jobs) == 0
        )
        qapp.processEvents()
        assert dlg.isVisible() is False
        assert workspace._compare_dialog is None
    finally:
        release.set()
        _shutdown_workspace(workspace)
