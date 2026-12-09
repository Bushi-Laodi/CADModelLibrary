"""Unit tests for P6.2 version control UI, async task adapter, dialogs, and degrade mode.

All tests use ``MockVersionControlService`` with deterministic synchronization
events (never real user project directories or SQLite databases).
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication, QWidget

from cad_library.contracts import TaskProgress
from cad_library.ui.version_control import (
    MockVersionControlService,
    VersionControlController,
)
from cad_library.ui.version_control.controller import (
    PROGRESS_BAR_MAX,
    WorkerTask,
    format_progress_text,
    map_progress_to_bar,
)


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


# ==============================================================================
# Stage 1: Async Task Adapter, Progress Mapping, Throttling, Mutex & Shutdown
# ==============================================================================


def test_progress_mapping_indeterminate_empty_and_large_bytes() -> None:
    # Indeterminate progress (total=None) -> (0, 0)
    indet = TaskProgress("正在枚举工作区文件", 5, None, "files")
    assert map_progress_to_bar(indet) == (0, 0)
    assert "正在枚举工作区文件" in format_progress_text(indet)

    # Empty manifest (0/0) -> no division by zero, displays "无受管文件"
    empty = TaskProgress("正在计算文件哈希", 0, 0, "files")
    assert map_progress_to_bar(empty) == (PROGRESS_BAR_MAX, PROGRESS_BAR_MAX)
    assert "无受管文件" in format_progress_text(empty)

    # Large 64-bit byte total (> 2^31-1) maps cleanly to 0..1000
    ten_gib = 10 * 1024 * 1024 * 1024
    large = TaskProgress("正在读取大文件", ten_gib // 4, ten_gib, "bytes")
    assert map_progress_to_bar(large) == (250, PROGRESS_BAR_MAX)
    assert "25%" in format_progress_text(large)


def test_worker_task_throttling_preserves_phase_changes_and_completion() -> None:
    emitted: list[TaskProgress] = []
    cancel_ev = threading.Event()
    wt = WorkerTask(
        task_id=42,
        cancel_event=cancel_ev,
        emit_progress=lambda _tid, p: emitted.append(p),
        throttle_seconds=60.0,
    )
    assert not wt.is_cancelled()
    wt.report_progress(TaskProgress("阶段A", 0, 100, "files"))
    for i in range(1, 50):
        wt.report_progress(TaskProgress("阶段A", i, 100, "files"))
    wt.report_progress(TaskProgress("阶段B", 0, 10, "files"))
    wt.report_progress(TaskProgress("阶段B", 10, 10, "files"))

    assert [p.phase for p in emitted] == ["阶段A", "阶段B", "阶段B"]
    assert emitted[-1].completed == 10

    cancel_ev.set()
    assert wt.is_cancelled()


def test_controller_repo_mutex_and_stale_scan_filtering_and_shutdown(
    qapp: QApplication,
) -> None:
    service = MockVersionControlService()
    scan_started = threading.Event()
    scan_release = threading.Event()
    service.scan_gates["repo-engine"] = (scan_started, scan_release)

    controller = VersionControlController(service)
    received_scans: list[tuple[int, str]] = []
    controller.scan_succeeded.connect(
        lambda tid, rid, _prev: received_scans.append((tid, rid))
    )

    try:
        controller.open_project("repo-engine")
        _pump_until(lambda: len(controller._active_jobs) == 0)

        tid = controller.scan_changes("repo-engine")
        assert tid is not None
        assert scan_started.wait(timeout=5.0)

        # Same-repo mutual exclusion blocks overlapping scan and config save
        assert controller.is_repo_busy("repo-engine")
        assert controller.scan_changes("repo-engine") is None
        assert controller.update_file_types("repo-engine", ("step",)) is None

        # Switching away invalidates the in-flight scan result
        controller.leave_project()
        scan_release.set()
        _pump_until(lambda: not controller.is_repo_busy("repo-engine"))
        qapp.processEvents()
        assert received_scans == []
    finally:
        scan_release.set()
        controller.begin_shutdown()
        _pump_until(lambda: controller.is_shutdown)


# ==============================================================================
# Stage 2: Project Registration UI
# ==============================================================================


def _shutdown_workspace(workspace: Any) -> None:
    workspace.begin_shutdown()
    _pump_until(lambda: workspace.is_shutdown)


def test_register_dialog_validation_picker_and_types(
    qapp: QApplication, tmp_path: Path
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    picked_dir = tmp_path / "PumpAssembly"
    picked_dir.mkdir()
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        dlg = workspace.open_register_dialog(
            directory_picker=lambda _p, _cap: str(picked_dir)
        )
        _pump_until(lambda: dlg.state == "ready")

        assert dlg.available_file_type_ids() == ["step", "stl"]
        assert dlg.selected_file_type_ids() == ["step", "stl"]

        dlg.set_project_name("   ")
        dlg.trigger_submit()
        assert "工程名称" in dlg.error_text

        dlg.set_project_name("")
        dlg.trigger_browse()
        assert dlg.root_path_text() == str(picked_dir)
        assert dlg.project_name() == "PumpAssembly"

        dlg.set_file_type_checked("step", False)
        dlg.set_file_type_checked("stl", False)
        dlg.trigger_submit()
        assert "文件类型" in dlg.error_text

        dlg.trigger_cancel()
        qapp.processEvents()
        assert not dlg.isVisible()
    finally:
        _shutdown_workspace(workspace)


def test_register_empty_project_succeeds_and_navigates_to_v1(
    qapp: QApplication, tmp_path: Path
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService(empty=True)
    workspace = VersionControlWorkspace(service)
    empty_dir = tmp_path / "EmptyCADProject"
    empty_dir.mkdir()
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "empty")

        dlg = workspace.open_register_dialog(
            directory_picker=lambda _p, _cap: str(empty_dir)
        )
        _pump_until(lambda: dlg.state == "ready")

        dlg.trigger_browse()
        dlg.set_project_name("空工程测试")
        dlg.set_file_type_checked("stl", False)
        dlg.trigger_submit()

        _pump_until(
            lambda: workspace.current_view == "project"
            and workspace.project_page.project is not None
            and workspace.project_page.project.name == "空工程测试"
            and workspace.project_page.history_tree.commit_versions() == [1]
        )

        proj = workspace.project_page.project
        assert proj is not None
        assert proj.file_count == 0
        assert proj.file_type_ids == ("step",)
        assert not dlg.isVisible()

        workspace.show_project_list()
        _pump_until(lambda: len(workspace.project_list_page.projects) == 1)
        assert workspace.project_list_page.projects[0].repo_id == proj.repo_id
    finally:
        _shutdown_workspace(workspace)


def test_register_failure_preserves_form_inputs(
    qapp: QApplication, tmp_path: Path
) -> None:
    from cad_library.exceptions import VersionControlError
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    service.register_error = VersionControlError(
        "ROOT_ALREADY_BOUND", "该工程目录已绑定到其他工程。"
    )
    workspace = VersionControlWorkspace(service)
    target_dir = tmp_path / "DuplicateRoot"
    target_dir.mkdir()
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        dlg = workspace.open_register_dialog()
        _pump_until(lambda: dlg.state == "ready")

        dlg.set_project_name("重复目录工程")
        dlg.set_root_path(str(target_dir))
        dlg.set_file_type_checked("stl", False)
        dlg.trigger_submit()

        _pump_until(lambda: dlg.state == "ready" and "已绑定" in dlg.error_text)
        assert dlg.project_name() == "重复目录工程"
        assert dlg.root_path_text() == str(target_dir)
        assert dlg.selected_file_type_ids() == ["step"]
        assert dlg.isVisible()
        dlg.trigger_cancel()
    finally:
        _shutdown_workspace(workspace)


def test_register_cancel_button_x_esc_and_publish_cutoff(
    qapp: QApplication, tmp_path: Path
) -> None:
    from PyQt6.QtGui import QCloseEvent

    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    dir_a = tmp_path / "CancelBtn"
    dir_b = tmp_path / "CancelXEsc"
    dir_c = tmp_path / "PublishCutoff"
    for d in (dir_a, dir_b, dir_c):
        d.mkdir()

    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        # 1. Cancel via button
        started = threading.Event()
        release = threading.Event()
        service.register_gate = (started, release)

        dlg = workspace.open_register_dialog()
        _pump_until(lambda: dlg.state == "ready")
        dlg.set_project_name("待取消工程A")
        dlg.set_root_path(str(dir_a))
        dlg.trigger_submit()
        assert started.wait(timeout=5.0)

        dlg.trigger_cancel()
        assert dlg.state == "cancelling"
        assert "正在请求取消" in dlg.progress_text
        assert dlg.isVisible()
        dlg.trigger_cancel()  # Repeat cancel ignored
        assert dlg.state == "cancelling"

        release.set()
        _pump_until(lambda: dlg.state == "ready" and "取消" in dlg.error_text)
        assert dlg.project_name() == "待取消工程A"

        # 2. Cancel via X (closeEvent) and Esc (reject)
        started2 = threading.Event()
        release2 = threading.Event()
        service.register_gate = (started2, release2)
        dlg.set_root_path(str(dir_b))
        dlg.trigger_submit()
        assert started2.wait(timeout=5.0)

        ev = QCloseEvent()
        dlg.closeEvent(ev)
        assert not ev.isAccepted()
        assert dlg.state == "cancelling"
        dlg.reject()
        assert dlg.isVisible()

        release2.set()
        _pump_until(lambda: dlg.state == "ready" and "取消" in dlg.error_text)

        # 3. Cancel after publish cutoff settles as real success
        service.register_gate = None
        pub_started = threading.Event()
        pub_release = threading.Event()
        service.register_publish_gate = (pub_started, pub_release)
        dlg.set_project_name("发布阶段工程")
        dlg.set_root_path(str(dir_c))
        dlg.trigger_submit()
        assert pub_started.wait(timeout=5.0)

        dlg.reject()
        assert dlg.state == "cancelling"
        pub_release.set()

        _pump_until(
            lambda: workspace.current_view == "project"
            and workspace.project_page.project is not None
            and workspace.project_page.project.name == "发布阶段工程"
        )
        assert not dlg.isVisible()
    finally:
        service.register_gate = None
        service.register_publish_gate = None
        _shutdown_workspace(workspace)


def test_register_during_page_switch_settles_without_hijacking_view(
    qapp: QApplication, tmp_path: Path
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.register_gate = (started, release)

    workspace = VersionControlWorkspace(service)
    new_dir = tmp_path / "BackgroundRegistered"
    new_dir.mkdir()
    try:
        workspace.ensure_loaded()
        _pump_until(lambda: workspace.project_list_page.state == "ready")

        dlg = workspace.open_register_dialog()
        _pump_until(lambda: dlg.state == "ready")
        dlg.set_project_name("切页注册工程")
        dlg.set_root_path(str(new_dir))
        dlg.trigger_submit()
        assert started.wait(timeout=5.0)

        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )

        release.set()
        _pump_until(
            lambda: any(
                p.name == "切页注册工程"
                for p in workspace.project_list_page.projects
            )
        )
        assert workspace.current_view == "project"
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.repo_id == "repo-engine"
    finally:
        release.set()
        _shutdown_workspace(workspace)


# ==============================================================================
# Stage 3: File Type Configuration UI
# ==============================================================================


def test_file_types_config_modify_and_same_config_skips_request(
    qapp: QApplication,
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )
        initial_gen = workspace.controller.config_generation("repo-engine")

        # 1. Identical config skips backend call
        dlg_same = workspace.open_file_types_dialog()
        assert dlg_same is not None
        _pump_until(lambda: dlg_same.state == "ready")
        assert dlg_same.available_file_type_ids() == ["step", "stl"]
        assert dlg_same.selected_file_type_ids() == ["step", "stl"]

        dlg_same.trigger_save()
        qapp.processEvents()
        assert not dlg_same.isVisible()
        assert service.update_file_types_calls == []
        assert workspace.controller.config_generation("repo-engine") == initial_gen

        # 2. Empty selection rejected locally
        dlg_edit = workspace.open_file_types_dialog()
        assert dlg_edit is not None
        _pump_until(lambda: dlg_edit.state == "ready")
        dlg_edit.set_file_type_checked("step", False)
        dlg_edit.set_file_type_checked("stl", False)
        dlg_edit.trigger_save()
        assert "至少保留一种" in dlg_edit.error_text
        assert service.update_file_types_calls == []

        # 3. Valid change saves via worker and bumps config_gen
        dlg_edit.set_file_type_checked("step", True)
        dlg_edit.trigger_save()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.file_type_ids == ("step",)
        )
        assert not dlg_edit.isVisible()
        assert service.update_file_types_calls == [("repo-engine", ("step",))]
        assert workspace.controller.config_generation("repo-engine") == initial_gen + 1
    finally:
        _shutdown_workspace(workspace)


def test_file_types_config_failure_preserves_selection(qapp: QApplication) -> None:
    from cad_library.exceptions import VersionControlError
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    service.update_file_types_error = VersionControlError(
        "REPOSITORY_BUSY", "仓库正在执行其他写操作，请稍后重试。"
    )
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )
        dlg = workspace.open_file_types_dialog()
        assert dlg is not None
        _pump_until(lambda: dlg.state == "ready")
        dlg.set_file_type_checked("stl", False)
        dlg.trigger_save()

        _pump_until(lambda: dlg.state == "ready" and "其他写操作" in dlg.error_text)
        assert dlg.selected_file_type_ids() == ["step"]
        assert dlg.isVisible()
        dlg.reject()
    finally:
        _shutdown_workspace(workspace)


# ==============================================================================
# Stage 4: Workspace Scan Progress & 4-Group Result UI
# ==============================================================================


def _collect_leaf_paths(item) -> list[tuple[str, str]]:
    """Collect (relative_path, reason_text) pairs from leaf file items under a tree node."""
    from PyQt6.QtCore import Qt

    results: list[tuple[str, str]] = []
    for idx in range(item.childCount()):
        child = item.child(idx)
        data = child.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and data and data[0] == "file":
            results.append((child.text(1), child.text(2)))
        else:
            results.extend(_collect_leaf_paths(child))
    return results


def test_scan_four_groups_lazy_unchanged_removal_reasons_and_no_commit_button(
    qapp: QApplication,
) -> None:
    from PyQt6.QtWidgets import QPushButton

    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )

        # Configure only "step" so STL files produce TRACKING_DISABLED in scan
        dlg_cfg = workspace.open_file_types_dialog()
        assert dlg_cfg is not None
        _pump_until(lambda: dlg_cfg.state == "ready")
        dlg_cfg.set_file_type_checked("stl", False)
        dlg_cfg.trigger_save()
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.file_type_ids == ("step",)
        )

        dlg = workspace.open_scan_dialog()
        assert dlg is not None
        _pump_until(lambda: dlg.state == "result")

        assert dlg.preview is not None
        assert not dlg.is_zero_diff_visible

        # 4 summary counters match preview summary
        s = dlg.preview.summary
        assert dlg.summary_texts() == (
            f"新增 {s.added}",
            f"修改 {s.modified}",
            f"删除 {s.deleted}",
            f"未变化 {s.unchanged}",
        )

        # ADDED / MODIFIED / DELETED expanded by default; UNCHANGED collapsed & lazy
        added_group = dlg.group_item("ADDED")
        modified_group = dlg.group_item("MODIFIED")
        deleted_group = dlg.group_item("DELETED")
        unchanged_group = dlg.group_item("UNCHANGED")
        assert added_group is not None and added_group.isExpanded()
        assert modified_group is not None and modified_group.isExpanded()
        assert deleted_group is not None and deleted_group.isExpanded()
        assert unchanged_group is not None and not unchanged_group.isExpanded()
        assert not dlg.is_unchanged_built

        # Verify deletion reasons ("停止跟踪" and "工作区路径缺失")
        deleted_leaves = dict(_collect_leaf_paths(deleted_group))
        assert "工作区路径缺失" in deleted_leaves.values()
        assert "停止跟踪" in deleted_leaves.values()

        # Expanding UNCHANGED lazily builds the subtree
        dlg.expand_unchanged_group()
        qapp.processEvents()
        assert dlg.is_unchanged_built
        unchanged_leaves = _collect_leaf_paths(unchanged_group)
        assert len(unchanged_leaves) == s.unchanged

        # Confirm P6.3 commit button is present and disabled until message is provided
        button_texts = [btn.text() for btn in dlg.findChildren(QPushButton)]
        assert "重新扫描" in button_texts
        assert "提交版本" in button_texts
        assert "关闭" in button_texts
        assert not dlg.is_commit_enabled

        dlg.reject()
    finally:
        _shutdown_workspace(workspace)


def test_scan_zero_diff_banner_and_empty_manifest_progress(qapp: QApplication) -> None:
    from cad_library.contracts import ChangePreview, ChangeSummary, TaskProgress
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-gripper")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gripper"
        )

        dlg = workspace.open_scan_dialog()
        assert dlg is not None
        _pump_until(lambda: dlg.state == "result")
        assert dlg.is_zero_diff_visible
        assert dlg.summary_texts()[0:3] == ("新增 0", "修改 0", "删除 0")

        # Also test 0/0 empty manifest progress does not divide by zero
        service.scan_progress_steps = [
            TaskProgress("正在枚举工作区文件", 0, None, "files"),
            TaskProgress("正在计算文件哈希", 0, 0, "files"),
        ]
        service.custom_scan_files["repo-gripper"] = ()
        dlg.trigger_rescan()
        _pump_until(lambda: dlg.state == "result" and dlg.preview is not None)
        assert dlg.is_zero_diff_visible
        assert dlg.summary_texts() == ("新增 0", "修改 0", "删除 0", "未变化 0")
        dlg.reject()
    finally:
        _shutdown_workspace(workspace)


def test_scan_offline_project_shows_root_unavailable_while_history_stays_browsable(
    qapp: QApplication,
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-gearbox")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-gearbox"
            and len(workspace.project_page.history_tree.commit_ids()) == 2
        )
        assert workspace.project_page.project is not None
        assert workspace.project_page.project.workspace_status == "UNAVAILABLE"

        dlg = workspace.open_scan_dialog()
        assert dlg is not None
        _pump_until(lambda: dlg.state == "error")
        assert "不可用" in dlg.message_text or "离线" in dlg.message_text
        # History remains browsable underneath
        assert len(workspace.project_page.history_tree.commit_ids()) == 2
        dlg.reject()
    finally:
        _shutdown_workspace(workspace)


def test_scan_cancel_via_button_close_event_and_esc_plus_same_repo_mutex(
    qapp: QApplication,
) -> None:
    from PyQt6.QtGui import QCloseEvent

    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.scan_gates["repo-engine"] = (started, release)
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )

        # 1. Cancel via top-right X (closeEvent) while busy
        dlg = workspace.open_scan_dialog()
        assert dlg is not None
        assert started.wait(timeout=5.0)
        qapp.processEvents()

        # Same-repo mutex: config dialog cannot open while scan is active
        assert workspace.controller.is_repo_busy("repo-engine")
        assert workspace.open_file_types_dialog() is None

        ev = QCloseEvent()
        dlg.closeEvent(ev)
        assert not ev.isAccepted()
        assert dlg.state == "cancelling"
        assert "正在请求取消" in dlg.progress_text
        assert dlg.isVisible()

        release.set()
        _pump_until(lambda: dlg.state == "cancelled")
        assert not workspace.controller.is_repo_busy("repo-engine")

        # 2. Rescan and cancel via Esc (reject())
        started.clear()
        release.clear()
        dlg.trigger_rescan()
        assert started.wait(timeout=5.0)

        dlg.reject()
        assert dlg.state == "cancelling"
        assert dlg.isVisible()
        release.set()
        _pump_until(lambda: dlg.state == "cancelled")

        # 3. Once settled, close works normally
        dlg.reject()
        assert not dlg.isVisible()
    finally:
        release.set()
        _shutdown_workspace(workspace)


def test_config_update_invalidates_open_scan_dialog_results(
    qapp: QApplication,
) -> None:
    from cad_library.ui.version_control import VersionControlWorkspace

    service = MockVersionControlService()
    workspace = VersionControlWorkspace(service)
    try:
        workspace.open_project("repo-engine")
        _pump_until(
            lambda: workspace.project_page.project is not None
            and workspace.project_page.project.repo_id == "repo-engine"
        )

        scan_dlg = workspace.open_scan_dialog()
        assert scan_dlg is not None
        _pump_until(lambda: scan_dlg.state == "result")
        assert scan_dlg.preview is not None

        # Update file types -> open scan dialog results must be invalidated
        cfg_dlg = workspace.open_file_types_dialog()
        assert cfg_dlg is not None
        _pump_until(lambda: cfg_dlg.state == "ready")
        cfg_dlg.set_file_type_checked("stl", False)
        cfg_dlg.trigger_save()

        _pump_until(lambda: scan_dlg.state == "stale")
        assert scan_dlg.preview is None
        assert "已更新" in scan_dlg.message_text
        scan_dlg.reject()
    finally:
        _shutdown_workspace(workspace)


# ==============================================================================
# Stage 5: P6 Degrade Mode & MainWindow Shutdown Lifecycle
# ==============================================================================


class _StubModelService:
    """Minimal ModelServicePort stub for MainWindow P5/P6 isolation tests."""

    def list_categories(self) -> list[Any]:
        return []

    def search_models(self, _query: Any) -> list[Any]:
        return []

    def list_models(self, _category_id: int | None = None) -> list[Any]:
        return []


class _StubPreview(QWidget):
    load_finished = pyqtSignal(str)
    load_failed = pyqtSignal(str)
    status_changed = pyqtSignal(str)
    shutdown_finished = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.state: str = "empty"

    def clear(self) -> None:
        pass

    def load_file_async(self, _path: Path) -> int:
        return 1

    def reset_camera(self) -> None:
        pass

    def begin_shutdown(self) -> None:
        self.state = "shutdown"
        QTimer.singleShot(0, self.shutdown_finished.emit)


class _StubThumbnailWorkflow(QObject):
    finished = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)
    cancelled = pyqtSignal(int)
    shutdown_finished = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.is_shutdown: bool = False

    def begin_shutdown(self) -> None:
        self.is_shutdown = True
        QTimer.singleShot(0, self.shutdown_finished.emit)


def test_p6_degrade_mode_blocks_mock_fallback_and_keeps_p5_library_working(
    qapp: QApplication,
) -> None:
    from cad_library.ui.main_window import MainWindow

    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    shutdown_count = 0

    def _on_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    win.shutdown_finished.connect(_on_shutdown)
    try:
        win.set_version_control_unavailable("SQLite 版本库初始化失败：存储目录不可写")
        win.show_module("version_control")
        qapp.processEvents()

        ws = win.version_control_workspace
        assert ws.is_unavailable
        assert ws.current_view == "unavailable"
        assert ws.unavailable_reason is not None
        assert "SQLite" in ws.unavailable_reason
        # Must NOT silently load MockVersionControlService projects
        assert ws.project_list_page.projects == []
        assert ws.open_register_dialog() is None
        assert ws.open_file_types_dialog() is None
        assert ws.open_scan_dialog() is None

        # Switching back to P5 model library remains fully functional
        win.show_module("library")
        qapp.processEvents()
        assert win.active_module == "library"
    finally:
        win.begin_shutdown()
        _pump_until(lambda: shutdown_count == 1)
        assert win.is_shutdown
        win.deleteLater()


def test_main_window_shutdown_drains_inflight_scan_task(
    qapp: QApplication,
) -> None:
    from cad_library.ui.main_window import MainWindow

    service = MockVersionControlService()
    started = threading.Event()
    release = threading.Event()
    service.scan_gates["repo-engine"] = (started, release)

    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    shutdown_count = 0

    def _on_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    win.shutdown_finished.connect(_on_shutdown)
    try:
        win.set_version_control_service(service)
        win.show_module("version_control")
        ws = win.version_control_workspace
        ws.open_project("repo-engine")
        _pump_until(
            lambda: ws.project_page.project is not None
            and ws.project_page.project.repo_id == "repo-engine"
        )

        scan_dlg = ws.open_scan_dialog()
        assert scan_dlg is not None
        assert started.wait(timeout=5.0)

        # Trigger window shutdown while scan worker is blocked in flight
        win.begin_shutdown()
        qapp.processEvents()
        assert shutdown_count == 0
        assert not win.is_shutdown

        # Release worker gate -> worker observes cancellation and drains cleanly
        release.set()
        _pump_until(lambda: shutdown_count == 1)
        assert win.is_shutdown
        assert ws.is_shutdown
    finally:
        release.set()
        if not win.is_shutdown:
            win.begin_shutdown()
            _pump_until(lambda: win.is_shutdown)
        win.deleteLater()
