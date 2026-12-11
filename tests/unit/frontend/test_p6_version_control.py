"""Unit tests for P6.1 project version control UI, mock service, and navigation."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QStackedWidget

from cad_library.contracts import (
    CommitDetail,
    CommitRecord,
    ProjectRecord,
    VersionControlPort,
)
from cad_library.core.cad import CadLoader
from cad_library.core.rendering import ThumbnailRenderer
from cad_library.exceptions import VersionControlError
from cad_library.ui import MainWindow, ThumbnailWorkflow
from cad_library.ui.version_control import (
    HistoryTreeWidget,
    MockVersionControlService,
    ProjectListPage,
    ProjectVersionPage,
    VersionControlController,
    VersionControlPreviewPanel,
    VersionControlWorkspace,
)
from cad_library.ui.widgets import ModelPreviewWidget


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


def test_p6_modules_import_and_mock_satisfies_contract() -> None:
    service = MockVersionControlService()
    projects = service.list_projects()
    assert len(projects) >= 3
    assert all(isinstance(p, ProjectRecord) for p in projects)

    # Confirm presence of available multi-version, empty-v1, and unavailable projects
    statuses = {p.workspace_status for p in projects}
    assert statuses == {"AVAILABLE", "UNAVAILABLE"}

    engine_history = service.get_history("repo-engine")
    assert all(isinstance(c, CommitRecord) for c in engine_history)
    assert [c.version_number for c in engine_history] == [3, 2, 1]

    detail_v2 = service.get_commit_detail("repo-engine", "eng-c2")
    assert isinstance(detail_v2, CommitDetail)
    assert {fc.status for fc in detail_v2.file_changes} == {"ADDED", "MODIFIED"}

    detail_v3 = service.get_commit_detail("repo-engine", "eng-c3")
    assert len(detail_v3.file_changes) == 1
    assert detail_v3.file_changes[0].status == "DELETED"

    # Structural compatibility check against frozen Protocol attributes
    for method_name in (
        "list_projects",
        "get_project",
        "list_file_types",
        "register_project",
        "update_file_types",
        "scan_changes",
        "commit",
        "preview_rebind",
        "confirm_rebind",
        "get_history",
        "get_commit_detail",
        "get_snapshot_files",
        "prepare_preview",
        "release_preview",
        "compare_versions",
        "export_version",
        "export_files",
        "verify_repository",
    ):
        assert hasattr(VersionControlPort, method_name)
        assert callable(getattr(service, method_name))


def test_project_list_displays_projects_and_unavailable_status(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        list_page = workspace.project_list_page
        assert set(list_page.card_repo_ids()) == {
            "repo-engine",
            "repo-gripper",
            "repo-gearbox",
        }
        offline_projects = [
            p for p in list_page.projects if p.workspace_status == "UNAVAILABLE"
        ]
        assert len(offline_projects) == 1
        assert offline_projects[0].repo_id == "repo-gearbox"
    finally:
        _shutdown_workspace(workspace)


def test_project_list_empty_state(qapp: QApplication) -> None:
    service = MockVersionControlService(empty=True)
    workspace = VersionControlWorkspace(service)
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "empty")

        assert workspace.project_list_page.projects == []
        assert workspace.project_list_page.card_repo_ids() == []
    finally:
        _shutdown_workspace(workspace)


def test_project_list_load_failure_and_retry(qapp: QApplication) -> None:
    service = MockVersionControlService()
    service.list_projects_error = VersionControlError("REPOSITORY_ERROR", "模拟列表加载失败")
    workspace = VersionControlWorkspace(service)
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "error")
        assert "模拟列表加载失败" in workspace.project_list_page.error_message

        # Clear injected failure and trigger retry
        service.list_projects_error = None
        workspace.refresh_projects()
        _pump_until(lambda: workspace.project_list_page.state == "ready")
        assert len(workspace.project_list_page.projects) == 3
    finally:
        _shutdown_workspace(workspace)


def test_navigate_to_project_and_offline_history_browsable(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        # Click offline project card -> opens project version page with offline banner + history
        workspace.project_list_page.open_project_card("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gearbox"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )

        assert workspace.current_view == "project"
        assert workspace.project_page.is_offline_banner_visible
        assert workspace.project_page.preview_panel.state == "idle"

        # Return to project list
        workspace.show_project_list()
        assert workspace.current_view == "list"
        assert workspace.controller.active_repo_id is None
    finally:
        _shutdown_workspace(workspace)


def test_history_tree_order_expand_collapse_groups_and_preview_placeholder(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [3, 2, 1])

        # Expand V2 (has ADDED + MODIFIED)
        tree.set_expanded("eng-c2", True)
        _pump_until(lambda: tree.commit_state("eng-c2") == "loaded")
        assert tree.is_expanded("eng-c2")
        assert tree.group_names_for_commit("eng-c2") == ["新增", "修改"]
        assert set(tree.file_paths_for_commit("eng-c2")) == {
            "Parts/ConnectingRod.stl",
            "Parts/Piston.step",
        }

        # Collapse V2
        tree.set_expanded("eng-c2", False)
        assert not tree.is_expanded("eng-c2")

        # Expand V3 (has DELETED with removal reason)
        tree.set_expanded("eng-c3", True)
        _pump_until(lambda: tree.commit_state("eng-c3") == "loaded")
        assert tree.group_names_for_commit("eng-c3") == ["删除"]
        assert tree.file_paths_for_commit("eng-c3") == ["Parts/ConnectingRod.stl"]

        # Simulate clicking a deleted file -> live historical preview shows parent version source V2
        tree.file_selected.emit(
            "repo-engine",
            "eng-c2",
            "来源 V2",
            "Parts/ConnectingRod.stl",
            "DELETED",
        )
        preview = workspace.project_page.preview_panel
        _pump_until(lambda: preview.state == "showing")
        assert preview.selected_path == "Parts/ConnectingRod.stl"
        assert preview.source_version_label == "来源 V2"
        assert preview.has_model() is True
    finally:
        _shutdown_workspace(workspace)


def test_empty_commit_displays_no_changes_message(qapp: QApplication) -> None:
    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-gripper")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [2, 1])

        tree.set_expanded("grip-c1", True)
        _pump_until(lambda: tree.commit_state("grip-c1") == "loaded")
        assert tree.group_names_for_commit("grip-c1") == []
        assert "本次提交没有文件变更" in tree.card_body_text("grip-c1")
    finally:
        _shutdown_workspace(workspace)


def test_commit_detail_failure_and_retry(qapp: QApplication) -> None:
    service = MockVersionControlService()
    service.fail_detail_once[("repo-engine", "eng-c2")] = VersionControlError(
        "REPOSITORY_ERROR", "临时读取明细失败"
    )
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        tree = workspace.project_page.history_tree
        _pump_until(lambda: tree.commit_versions() == [3, 2, 1])

        tree.set_expanded("eng-c2", True)
        _pump_until(lambda: tree.commit_state("eng-c2") == "error")
        assert "临时读取明细失败" in tree.card_body_text("eng-c2")

        # Retry succeeds on second attempt
        tree.retry_commit("eng-c2")
        _pump_until(lambda: tree.commit_state("eng-c2") == "loaded")
        assert tree.group_names_for_commit("eng-c2") == ["新增", "修改"]
    finally:
        _shutdown_workspace(workspace)


def test_switching_projects_discards_stale_responses(qapp: QApplication) -> None:
    service = MockVersionControlService()
    eng_hist_started = threading.Event()
    eng_hist_release = threading.Event()
    eng_proj_started = threading.Event()
    eng_proj_release = threading.Event()
    service.history_gates["repo-engine"] = (eng_hist_started, eng_hist_release)
    service.project_gates["repo-engine"] = (eng_proj_started, eng_proj_release)

    workspace = VersionControlWorkspace(service)
    try:
        # Start opening repo-engine (blocked in worker thread)
        workspace.open_project("repo-engine")
        assert eng_hist_started.wait(timeout=5.0)
        assert eng_proj_started.wait(timeout=5.0)

        # Immediately switch to repo-gripper before repo-engine finishes
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gripper"
            and workspace.project_page.history_tree.commit_versions() == [2, 1]
        )

        # Release the old repo-engine worker responses and pump Qt events
        eng_proj_release.set()
        eng_hist_release.set()
        _pump_until(lambda: len(workspace.controller._active_jobs) == 0)
        qapp.processEvents()

        # Active page must still show repo-gripper, NOT overwritten by repo-engine
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.repo_id == "repo-gripper"
        assert workspace.project_page.history_tree.repo_id == "repo-gripper"
        assert workspace.project_page.history_tree.commit_versions() == [2, 1]
    finally:
        eng_proj_release.set()
        eng_hist_release.set()
        _shutdown_workspace(workspace)


def test_main_window_module_navigation_and_shutdown(
    qapp: QApplication, tmp_path: Path
) -> None:
    from tests.unit.frontend.test_main_window import _MockModelService

    loader = CadLoader()
    model_service = _MockModelService(tmp_path / "lib", loader)
    preview = ModelPreviewWidget(loader)
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(model_service, renderer, loader, tmp_path / "staging")
    window = MainWindow(model_service, preview, workflow)

    vc_service = MockVersionControlService()
    window.set_version_control_service(vc_service)

    try:
        assert window.active_module == "library"

        # Switch to P6 Version Control
        window.show_module("version_control")
        assert window.active_module == "version_control"
        _pump_until(
            lambda: window.version_control_workspace.project_list_page.state == "ready"
        )
        assert len(window.version_control_workspace.project_list_page.projects) == 3

        # Switch back to P5 Model Library
        window.show_module("library")
        assert window.active_module == "library"
    finally:
        window.begin_shutdown()
        _pump_until(lambda: window.is_shutdown)
        assert window.version_control_workspace.is_shutdown
        assert preview.state == "shutdown"
        assert workflow.is_shutdown


def test_preview_panel_states(qapp: QApplication) -> None:
    panel = VersionControlPreviewPanel()
    assert panel.state == "idle"
    assert panel.selected_path is None

    panel.show_loading("Parts/Piston.step", "来源 V2")
    assert panel.state == "loading"
    assert panel.selected_path == "Parts/Piston.step"

    panel.show_error("模型解析失败")
    assert panel.state == "error"
    assert "模型解析失败" in panel.status_message

    panel.clear()
    assert panel.state == "idle"
    assert panel.selected_path is None


def test_shown_main_window_navigation_buttons_switch_default_modules(
    qapp: QApplication, tmp_path: Path,
) -> None:
    from tests.unit.frontend.test_main_window import _make_window

    window, _, _, _ = _make_window(tmp_path)
    try:
        window.show()
        qapp.processEvents()

        central = window.centralWidget()
        nav = window._module_nav
        stack = window._module_stack
        library_button, version_button = window._nav_library_btn, window._nav_vc_btn
        assert nav.parentWidget() is central
        assert nav.isVisible()
        assert central.rect().contains(nav.geometry())
        assert nav.geometry().bottom() < stack.geometry().top()
        assert isinstance(stack, QStackedWidget)
        assert stack.count() == 2
        assert [button.text() for button in (library_button, version_button)] == [
            "模型库", "工程版本管理",
        ]
        for button in (library_button, version_button):
            assert button.isVisible()
            assert not button.rect().isEmpty()
            assert central.childAt(button.mapTo(central, button.rect().center())) is button

        assert window.active_module == "library"
        library_page = stack.currentWidget()
        assert library_page is window._library_page
        if qapp.platformName() == "windows":
            from ctypes import WinDLL
            from ctypes.wintypes import HWND

            get_parent = WinDLL("user32").GetParent
            get_parent.argtypes = (HWND,)
            get_parent.restype = HWND
            stack_handle = stack.windowHandle()
            library_handle = library_page.windowHandle()
            assert stack_handle is not None and library_handle is not None
            # Qt widget parenting alone misses the native window that can cover the bar.
            assert get_parent(int(library_handle.winId())) == int(stack_handle.winId())
        assert not window._toolbar.isVisible()
        assert all(
            button.isVisible()
            for button in (
                window._import_btn,
                window._batch_import_btn,
                window._refresh_btn,
                window._edit_btn,
                window._delete_btn,
                window._export_btn,
            )
        )

        QTest.mouseClick(version_button, Qt.MouseButton.LeftButton)
        # Mock test explicitly injects MockVersionControlService (MainWindow no longer defaults to Mock)
        window.set_version_control_service(MockVersionControlService())
        workspace = window.version_control_workspace
        assert window.active_module == "version_control"
        assert stack.currentWidget() is workspace
        _pump_until(lambda: workspace.project_list_page.state == "ready")
        assert {project.name for project in workspace.project_list_page.projects} == {
            "发动机装配", "机器人夹具", "减速器箱体",
        }

        QTest.mouseClick(library_button, Qt.MouseButton.LeftButton)
        assert window.active_module == "library"
        assert stack.currentWidget() is library_page
        assert not window._toolbar.isVisible()
    finally:
        window.begin_shutdown()
        _pump_until(lambda: window.is_shutdown)
    assert window.version_control_workspace.is_shutdown
