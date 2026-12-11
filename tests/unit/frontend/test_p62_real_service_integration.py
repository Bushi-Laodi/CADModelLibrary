"""Real-service frontend integration tests for P6.2 wiring, degrade mode, and lifecycle.

IMPORTANT: Unlike ``test_p6_version_control.py`` and ``test_p62_version_control_ui.py``
(which use ``MockVersionControlService`` for isolated UI unit testing), every test
in this module connects ``MainWindow`` and ``VersionControlWorkspace`` to the REAL
``VersionControlService``, real SQLite database, real CAS storage, and real Windows
instance lock inside pytest ``tmp_path`` directories.
"""

from __future__ import annotations

import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication, QWidget

from cad_library.config import LibraryConfig, VersionControlConfig
from cad_library.contracts import ModelMetadata, TaskContext
from cad_library.core.cad import CadLoader
from cad_library.exceptions import VersionControlError
from cad_library.repositories.database import Database
from cad_library.services.model_service import ModelService
from cad_library.services.version_control_service import VersionControlService
from cad_library.ui.main_window import MainWindow
from cad_library.ui.version_control import VersionControlRuntime

FIXTURE_STL = Path(__file__).resolve().parents[2] / "fixtures" / "test_sphere.stl"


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


class _StubModelService:
    """Minimal ModelServicePort stub when P5 DB is not under test."""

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


def _shutdown_window(win: MainWindow) -> None:
    if not win.is_shutdown:
        win.begin_shutdown()
        _pump_until(lambda: win.is_shutdown)
    win.deleteLater()


def _collect_leaf_paths(item: Any) -> dict[str, str]:
    results: dict[str, str] = {}
    for idx in range(item.childCount()):
        child = item.child(idx)
        data = child.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and data and data[0] == "file":
            results[child.text(1)] = child.text(2)
        else:
            results.update(_collect_leaf_paths(child))
    return results


class _GatedRealServiceProxy:
    """Transparent proxy delegating every call to a real VersionControlService,
    with an optional deterministic barrier before ``scan_changes`` for cancel tests.
    """

    def __init__(
        self,
        real: VersionControlService,
        scan_gate: tuple[threading.Event, threading.Event],
    ) -> None:
        self._real = real
        self._scan_gate = scan_gate

    def scan_changes(self, repo_id: str, task: TaskContext) -> Any:
        started, release = self._scan_gate
        started.set()
        release.wait(timeout=10.0)
        return self._real.scan_changes(repo_id, task)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


# ==============================================================================
# 1. Default MainWindow state must NEVER inject MockVersionControlService
# ==============================================================================


def test_main_window_defaults_to_unavailable_never_mock(qapp: QApplication) -> None:
    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    try:
        win.show_module("version_control")
        qapp.processEvents()
        ws = win.version_control_workspace
        assert ws.service is None
        assert ws.is_unavailable
        assert ws.current_view == "unavailable"
        assert ws.project_list_page.projects == []
        assert ws.open_register_dialog() is None
    finally:
        _shutdown_window(win)


# ==============================================================================
# 2. Full real-service register -> file types -> scan -> persistence flow
# ==============================================================================


def test_real_service_register_file_types_scan_and_persistence_in_main_window(
    qapp: QApplication, tmp_path: Path
) -> None:
    p6_root = tmp_path / "p6_data"
    config = VersionControlConfig(p6_root)

    project_dir = tmp_path / "ValveAssembly"
    (project_dir / "Assembly").mkdir(parents=True)
    (project_dir / "Parts").mkdir(parents=True)
    (project_dir / "Assembly" / "Main.step").write_bytes(b"ISO-10303-21;V1_MAIN;")
    (project_dir / "Parts" / "Bolt.step").write_bytes(b"ISO-10303-21;V1_BOLT;")
    (project_dir / "Parts" / "Mesh.stl").write_bytes(b"solid mesh\nendsolid mesh\n")

    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    registered_repo_id: str | None = None

    with VersionControlRuntime.open_for_window(win, config) as runtime:
        try:
            assert not runtime.degraded
            assert isinstance(runtime.service, VersionControlService)
            win.show_module("version_control")
            ws = win.version_control_workspace
            assert ws.service is runtime.service
            assert not ws.is_unavailable

            _pump_until(lambda: ws.project_list_page.state == "empty")

            # Register real project via RegisterProjectDialog
            reg_dlg = ws.open_register_dialog()
            assert reg_dlg is not None
            _pump_until(lambda: reg_dlg.state == "ready")
            reg_dlg.set_project_name("阀门总成")
            reg_dlg.set_root_path(str(project_dir))
            reg_dlg.trigger_submit()

            _pump_until(
                lambda: ws.current_view == "project"
                and ws.project_page.project is not None
                and ws.project_page.project.name == "阀门总成"
            )
            proj = ws.project_page.project
            assert proj is not None
            registered_repo_id = proj.repo_id
            assert proj.version_number == 1
            assert proj.file_count == 3
            assert proj.file_type_ids == ("step", "stl")

            # Mutate real workspace files: add 1, modify 1, delete 1, leave 1 unchanged
            (project_dir / "Parts" / "NewPlate.step").write_bytes(b"ISO-10303-21;NEW;")
            (project_dir / "Assembly" / "Main.step").write_bytes(b"ISO-10303-21;V2_MAIN;")
            (project_dir / "Parts" / "Bolt.step").unlink()

            # Scan real workspace via ScanChangesDialog
            scan_dlg = ws.open_scan_dialog()
            assert scan_dlg is not None
            _pump_until(lambda: scan_dlg.state == "result")
            assert scan_dlg.preview is not None
            assert scan_dlg.summary_texts() == ("新增 1", "修改 1", "删除 1", "未变化 1")
            assert not scan_dlg.is_zero_diff_visible

            deleted_group = scan_dlg.group_item("DELETED")
            assert deleted_group is not None
            assert _collect_leaf_paths(deleted_group) == {
                "Parts/Bolt.step": "工作区路径缺失"
            }

            assert not scan_dlg.is_unchanged_built
            scan_dlg.expand_unchanged_group()
            qapp.processEvents()
            assert scan_dlg.is_unchanged_built
            unchanged_group = scan_dlg.group_item("UNCHANGED")
            assert unchanged_group is not None
            assert "Parts/Mesh.stl" in _collect_leaf_paths(unchanged_group)

            # Update file types via FileTypesDialog (disable stl) -> invalidates open scan
            cfg_dlg = ws.open_file_types_dialog()
            assert cfg_dlg is not None
            _pump_until(lambda: cfg_dlg.state == "ready")
            cfg_dlg.set_file_type_checked("stl", False)
            cfg_dlg.trigger_save()

            _pump_until(
                lambda: ws.project_page.project is not None
                and ws.project_page.project.file_type_ids == ("step",)
                and scan_dlg.state == "stale"
            )

            # Rescan -> Parts/Mesh.stl must now appear as DELETED ("停止跟踪")
            scan_dlg.trigger_rescan()
            _pump_until(lambda: scan_dlg.state == "result")
            deleted_after = _collect_leaf_paths(scan_dlg.group_item("DELETED"))
            assert deleted_after == {
                "Parts/Bolt.step": "工作区路径缺失",
                "Parts/Mesh.stl": "停止跟踪",
            }
            scan_dlg.reject()
        finally:
            _shutdown_window(win)

    # Reopen real service independently and verify persistence on SQLite
    assert registered_repo_id is not None
    with VersionControlService.open(config) as reopened:
        projects = reopened.list_projects()
        assert len(projects) == 1
        assert projects[0].repo_id == registered_repo_id
        assert projects[0].name == "阀门总成"
        assert projects[0].file_type_ids == ("step",)


# ==============================================================================
# 3. Real-service scan cancellation through ScanChangesDialog
# ==============================================================================


def test_real_service_scan_cancellation_through_dialog(
    qapp: QApplication, tmp_path: Path
) -> None:
    config = VersionControlConfig(tmp_path / "p6_cancel_data")
    project_dir = tmp_path / "CancelProject"
    project_dir.mkdir()
    (project_dir / "Part.step").write_bytes(b"ISO-10303-21;PART;")

    started = threading.Event()
    release = threading.Event()

    @contextmanager
    def _gated_opener(cfg: VersionControlConfig):
        with VersionControlService.open(cfg) as real_service:
            yield _GatedRealServiceProxy(real_service, (started, release))

    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    with VersionControlRuntime.open_for_window(
        win, config, service_opener=_gated_opener
    ) as runtime:
        try:
            assert not runtime.degraded
            win.show_module("version_control")
            ws = win.version_control_workspace
            _pump_until(lambda: ws.project_list_page.state == "empty")

            reg_dlg = ws.open_register_dialog()
            assert reg_dlg is not None
            _pump_until(lambda: reg_dlg.state == "ready")
            reg_dlg.set_project_name("取消扫描测试工程")
            reg_dlg.set_root_path(str(project_dir))
            reg_dlg.trigger_submit()
            _pump_until(
                lambda: ws.current_view == "project"
                and ws.project_page.project is not None
            )

            scan_dlg = ws.open_scan_dialog()
            assert scan_dlg is not None
            assert started.wait(timeout=5.0)

            # Cancel via Esc (reject()) before releasing barrier -> real service checks task.is_cancelled()
            scan_dlg.reject()
            assert scan_dlg.state == "cancelling"
            assert "正在请求取消" in scan_dlg.progress_text

            release.set()
            _pump_until(lambda: scan_dlg.state == "cancelled")
            assert "已取消" in scan_dlg.message_text
            scan_dlg.reject()
        finally:
            release.set()
            _shutdown_window(win)


# ==============================================================================
# 4. Real-service init failure degrades P6 without Mock & keeps real P5 working
# ==============================================================================


def test_real_service_init_failure_degrades_p6_and_preserves_real_p5_library(
    qapp: QApplication, tmp_path: Path
) -> None:
    p6_config = VersionControlConfig(tmp_path / "p6_locked_data")
    p5_config = LibraryConfig(tmp_path / "p5_data")
    p5_db = Database(p5_config.data_root)
    p5_db.initialize()
    loader = CadLoader()
    real_p5_service = ModelService(p5_config, p5_db, loader)

    # First holder acquires the real P6 Windows instance.lock
    with VersionControlService.open(p6_config):
        win = MainWindow(real_p5_service, _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
        with VersionControlRuntime.open_for_window(win, p6_config) as runtime:
            try:
                # Must degrade explicitly, NEVER fall back to MockVersionControlService
                assert runtime.degraded
                assert runtime.service is None
                assert runtime.degrade_reason is not None

                win.show_module("version_control")
                qapp.processEvents()
                ws = win.version_control_workspace
                assert ws.service is None
                assert ws.is_unavailable
                assert ws.current_view == "unavailable"
                assert ws.project_list_page.projects == []
                assert ws.open_register_dialog() is None

                # P5 real ModelService & MainWindow library continue working normally
                win.show_module("library")
                qapp.processEvents()
                assert win.active_module == "library"

                imported = real_p5_service.import_model(
                    FIXTURE_STL,
                    ModelMetadata(name="P5降级验证球体", description="P6降级时P5可用"),
                )
                win.refresh_models()
                _pump_until(
                    lambda: any(m.id == imported.id for m in win.model_records)
                )
                assert any(m.name == "P5降级验证球体" for m in win.model_records)

                win.show()
                qapp.processEvents()
                search_top = win._search_input.y()
                win.set_search_filters(keyword="no matching model")
                win.refresh_models()
                _pump_until(lambda: win._empty_label.isVisible())
                qapp.processEvents()
                assert not win.model_records
                assert win._search_input.y() == search_top
            finally:
                _shutdown_window(win)


# ==============================================================================
# 5. Window shutdown cancels & drains tasks BEFORE closing real service / DB lock
# ==============================================================================


def test_window_shutdown_cancels_and_drains_before_closing_real_service_lock(
    qapp: QApplication, tmp_path: Path
) -> None:
    config = VersionControlConfig(tmp_path / "p6_shutdown_order_data")
    project_dir = tmp_path / "ShutdownOrderProject"
    project_dir.mkdir()
    (project_dir / "Frame.step").write_bytes(b"ISO-10303-21;FRAME;")

    started = threading.Event()
    release = threading.Event()

    @contextmanager
    def _gated_opener(cfg: VersionControlConfig):
        with VersionControlService.open(cfg) as real_service:
            yield _GatedRealServiceProxy(real_service, (started, release))

    win = MainWindow(_StubModelService(), _StubPreview(), _StubThumbnailWorkflow())  # type: ignore[arg-type]
    shutdown_events: list[str] = []
    win.shutdown_finished.connect(lambda: shutdown_events.append("window_drained"))

    with VersionControlRuntime.open_for_window(
        win, config, service_opener=_gated_opener
    ) as runtime:
        try:
            win.show_module("version_control")
            ws = win.version_control_workspace
            _pump_until(lambda: ws.project_list_page.state == "empty")

            reg_dlg = ws.open_register_dialog()
            assert reg_dlg is not None
            _pump_until(lambda: reg_dlg.state == "ready")
            reg_dlg.set_project_name("关闭顺序测试工程")
            reg_dlg.set_root_path(str(project_dir))
            reg_dlg.trigger_submit()
            _pump_until(
                lambda: ws.current_view == "project"
                and ws.project_page.project is not None
            )

            scan_dlg = ws.open_scan_dialog()
            assert scan_dlg is not None
            assert started.wait(timeout=5.0)

            # Begin window shutdown while real scan task is still active
            win.begin_shutdown()
            qapp.processEvents()
            assert not win.is_shutdown
            assert shutdown_events == []
            assert not runtime.is_closed

            # While window is draining, real DB instance.lock must still be held
            with pytest.raises(VersionControlError) as exc_info:
                with VersionControlService.open(config):
                    pass
            assert exc_info.value.code == "REPOSITORY_BUSY"

            # Release scan barrier -> worker observes cancellation & drains -> window finishes shutdown
            release.set()
            _pump_until(lambda: win.is_shutdown)
            assert shutdown_events == ["window_drained"]
            assert ws.is_shutdown
        finally:
            release.set()
            _shutdown_window(win)
        # Only now, after window_drained, exiting the runtime closes the service
        shutdown_events.append("closing_service")

    assert runtime.is_closed
    assert shutdown_events == ["window_drained", "closing_service"]

    # Lock is now cleanly released so a fresh real service opens immediately
    with VersionControlService.open(config) as reopened:
        assert len(reopened.list_projects()) == 1
