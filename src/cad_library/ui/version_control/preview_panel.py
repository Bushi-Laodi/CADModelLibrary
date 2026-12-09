"""Independent P6 historical CAD 3D preview panel backed by CadLoader and VTK."""

from __future__ import annotations

import logging
import threading
import weakref
from typing import TYPE_CHECKING, Literal

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QShowEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import vtkmodules.qt

vtkmodules.qt.PyQtImpl = "PyQt6"

from vtkmodules.qt.QVTKRenderWindowInteractor import QVTKRenderWindowInteractor  # noqa: E402
from vtkmodules.vtkInteractionStyle import vtkInteractorStyleTrackballCamera  # noqa: E402

from cad_library.contracts import (  # noqa: E402
    PreviewSource,
    TaskProgress,
    VersionControlPort,
)
from cad_library.core.cad.loader import CadLoader  # noqa: E402
from cad_library.core.rendering.scene import ModelScene, SceneStyle  # noqa: E402
from cad_library.core.rendering.vtk_setup import ensure_vtk_rendering  # noqa: E402
from cad_library.exceptions import CadLibraryError, VersionControlError  # noqa: E402

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData

logger = logging.getLogger(__name__)

PreviewPanelState = Literal[
    "idle", "selected", "loading", "showing", "error", "closing", "shutdown"
]

_STATUS_TEXT = {
    "ADDED": "新增",
    "MODIFIED": "修改",
    "DELETED": "删除",
    "UNCHANGED": "未变化",
}


class _PreviewTaskContext:
    """Minimal TaskContext passed to ``VersionControlPort.prepare_preview``."""

    def __init__(self, cancel_event: threading.Event) -> None:
        self._cancel_event = cancel_event

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def report_progress(self, _progress: TaskProgress) -> None:
        return None


class _PreviewBridge(QObject):
    """Decoupled bridge delivering historical preview results to the GUI thread."""

    succeeded = pyqtSignal(int, int, str, str, object)
    # (delivery_id, seq, relative_path, version_label, vtkPolyData)
    failed = pyqtSignal(int, int, str, str, str)
    # (delivery_id, seq, relative_path, version_label, message)


class _HistoricalPreviewTask(QRunnable):
    """Sequential worker: prepare_preview -> CadLoader.load_polydata -> release_preview.

    Running preparation, CAD parsing, and ``finally: release_preview`` sequentially
    in one worker guarantees that temporary preview files remain readable until
    ``CadLoader.load_polydata`` actually finishes, and that stale or cancelled
    ``PreviewSource`` allocations are always released.
    """

    def __init__(
        self,
        task_id: int,
        seq: int,
        repo_id: str,
        commit_id: str,
        relative_path: str,
        version_label: str,
        service: VersionControlPort,
        loader: CadLoader,
        bridge_ref: weakref.ReferenceType[_PreviewBridge],
        cancel_event: threading.Event,
        accounting_lock: threading.Lock,
        active_tasks: set[int],
        cancel_events: dict[int, threading.Event],
        pending_deliveries: set[int],
        next_delivery_id_fn: object,
    ) -> None:
        super().__init__()
        self._task_id = task_id
        self._seq = seq
        self._repo_id = repo_id
        self._commit_id = commit_id
        self._relative_path = relative_path
        self._version_label = version_label
        self._service = service
        self._loader = loader
        self._bridge_ref = bridge_ref
        self._cancel_event = cancel_event
        self._accounting_lock = accounting_lock
        self._active_tasks = active_tasks
        self._cancel_events = cancel_events
        self._pending_deliveries = pending_deliveries
        self._next_delivery_id_fn = next_delivery_id_fn

    def run(self) -> None:
        source: PreviewSource | None = None
        polydata: object | None = None
        try:
            if self._cancel_event.is_set():
                return

            ctx = _PreviewTaskContext(self._cancel_event)
            try:
                source = self._service.prepare_preview(
                    self._repo_id, self._commit_id, self._relative_path, ctx
                )
            except VersionControlError as exc:
                if exc.code == "CANCELLED" or self._cancel_event.is_set():
                    return
                self._deliver_failed(exc.message or f"无法准备历史预览（{exc.code}）。")
                return
            except CadLibraryError as exc:
                if self._cancel_event.is_set():
                    return
                self._deliver_failed(str(exc))
                return
            except Exception:
                logger.exception(
                    "Unexpected error preparing historical preview: %s", self._relative_path
                )
                if not self._cancel_event.is_set():
                    self._deliver_failed(f"无法准备历史预览：{self._relative_path}")
                return

            if self._cancel_event.is_set():
                # Superseded before parsing started; finally will release_preview.
                return

            try:
                polydata = self._loader.load_polydata(source.local_path)
            except CadLibraryError as exc:
                if not self._cancel_event.is_set():
                    self._deliver_failed(str(exc))
                return
            except Exception:
                logger.exception(
                    "Unexpected error parsing historical CAD file: %s", self._relative_path
                )
                if not self._cancel_event.is_set():
                    self._deliver_failed(f"CAD 模型解析失败：{self._relative_path}")
                return

            if self._cancel_event.is_set():
                polydata = None
                return

            self._deliver_succeeded(polydata)
            polydata = None
        finally:
            polydata = None
            if source is not None:
                self._release_with_retry(source.preview_id)
            with self._accounting_lock:
                self._active_tasks.discard(self._task_id)
                self._cancel_events.pop(self._task_id, None)

    def _release_with_retry(self, preview_id: str) -> None:
        for attempt in range(2):
            try:
                self._service.release_preview(preview_id)
                return
            except Exception:
                if attempt == 1:
                    logger.warning(
                        "Failed to release historical preview resource %s", preview_id
                    )

    def _deliver_succeeded(self, polydata: object) -> None:
        bridge = self._bridge_ref()
        if bridge is None:
            return
        with self._accounting_lock:
            delivery_id = self._next_delivery_id_fn()  # type: ignore[operator]
            self._pending_deliveries.add(delivery_id)
        try:
            bridge.succeeded.emit(
                delivery_id,
                self._seq,
                self._relative_path,
                self._version_label,
                polydata,
            )
        except RuntimeError:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)

    def _deliver_failed(self, message: str) -> None:
        bridge = self._bridge_ref()
        if bridge is None:
            return
        with self._accounting_lock:
            delivery_id = self._next_delivery_id_fn()  # type: ignore[operator]
            self._pending_deliveries.add(delivery_id)
        try:
            bridge.failed.emit(
                delivery_id,
                self._seq,
                self._relative_path,
                self._version_label,
                message,
            )
        except RuntimeError:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)


class VersionControlPreviewPanel(QWidget):
    """Standalone right-hand 3D preview panel for P6 historical CAD models.

    Reuses ``CadLoader`` and ``ModelScene`` independently of P5
    ``ModelPreviewWidget``. All VTK rendering and scene updates execute on the
    GUI thread; preview preparation, CAD parsing, and temp-file release run
    sequentially on a dedicated ``QThreadPool``.
    """

    load_finished = pyqtSignal(str, str)  # (relative_path, version_label)
    load_failed = pyqtSignal(str, str)  # (relative_path, message)
    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        loader: CadLoader | None = None,
        style: SceneStyle | None = None,
    ) -> None:
        super().__init__(parent)
        ensure_vtk_rendering()

        self._loader = loader if loader is not None else CadLoader()
        self._service: VersionControlPort | None = None
        self._scene = ModelScene(
            style
            if style is not None
            else SceneStyle(
                model_color=(0.68, 0.78, 0.90),
                background=(0.93, 0.95, 0.98),
            )
        )

        self._state: PreviewPanelState = "idle"
        self._selected_path: str | None = None
        self._source_version_label: str = ""
        self._status_message: str = ""
        self._request_seq: int = 0
        self._vtk_initialized: bool = False
        self._is_closing: bool = False
        self._is_shutdown: bool = False
        self._shutdown_emitted: bool = False

        self._accounting_lock = threading.Lock()
        self._next_id: int = 0
        self._active_tasks: set[int] = set()
        self._pending_deliveries: set[int] = set()
        self._cancel_events: dict[int, threading.Event] = {}

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(20)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)

        self._bridge = _PreviewBridge(self)
        self._bridge.succeeded.connect(
            self._on_task_succeeded, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.failed.connect(
            self._on_task_failed, Qt.ConnectionType.QueuedConnection
        )

        self._interactor: QVTKRenderWindowInteractor | None = None
        self._build_ui()
        self.show_idle()

    def _alloc_id_locked(self) -> int:
        self._next_id += 1
        return self._next_id

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        frame = QFrame(self)
        frame.setObjectName("P6PreviewPanel")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(12)

        # Header row: title + source version badge + reset camera button
        header_row = QHBoxLayout()
        header_row.setSpacing(8)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)

        self._title_label = QLabel("三维模型预览", frame)
        self._title_label.setObjectName("P6CardTitle")
        title_col.addWidget(self._title_label)

        self._meta_label = QLabel("", frame)
        self._meta_label.setObjectName("P6CardMeta")
        self._meta_label.setWordWrap(True)
        title_col.addWidget(self._meta_label)

        header_row.addLayout(title_col, stretch=1)

        self._version_badge = QLabel("", frame)
        self._version_badge.setObjectName("P6BadgeVersion")
        self._version_badge.hide()
        header_row.addWidget(self._version_badge, alignment=Qt.AlignmentFlag.AlignTop)

        self._reset_btn = QPushButton("重置视角", frame)
        self._reset_btn.setObjectName("P6NavButton")
        self._reset_btn.setEnabled(False)
        self._reset_btn.setToolTip("重置三维预览相机视角")
        self._reset_btn.clicked.connect(self.reset_camera)
        header_row.addWidget(self._reset_btn, alignment=Qt.AlignmentFlag.AlignTop)

        layout.addLayout(header_row)

        # Viewport stack: Page 0 = status/message canvas, Page 1 = live VTK canvas
        self._viewport_stack = QStackedWidget(frame)

        self._canvas = QFrame(self._viewport_stack)
        self._canvas.setObjectName("P6PreviewCanvas")
        canvas_layout = QVBoxLayout(self._canvas)
        canvas_layout.setContentsMargins(24, 32, 24, 32)
        canvas_layout.setSpacing(8)
        canvas_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._headline_label = QLabel("", self._canvas)
        self._headline_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._headline_label.setWordWrap(True)
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        canvas_layout.addWidget(self._headline_label)

        self._detail_label = QLabel("", self._canvas)
        self._detail_label.setObjectName("P6Subtitle")
        self._detail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._detail_label.setWordWrap(True)
        canvas_layout.addWidget(self._detail_label)

        self._hint_label = QLabel("", self._canvas)
        self._hint_label.setObjectName("P6CardMeta")
        self._hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint_label.setWordWrap(True)
        canvas_layout.addWidget(self._hint_label)
        self._viewport_stack.addWidget(self._canvas)

        self._vtk_host = QWidget(self._viewport_stack)
        vtk_layout = QVBoxLayout(self._vtk_host)
        vtk_layout.setContentsMargins(0, 0, 0, 0)
        self._interactor = QVTKRenderWindowInteractor(self._vtk_host)
        render_window = self._interactor.GetRenderWindow()
        render_window.AddRenderer(self._scene.renderer)
        self._interactor.SetInteractorStyle(vtkInteractorStyleTrackballCamera())
        vtk_layout.addWidget(self._interactor, stretch=1)
        self._viewport_stack.addWidget(self._vtk_host)

        layout.addWidget(self._viewport_stack, stretch=1)
        outer.addWidget(frame)

    # ------------------------------------------------------------ Public properties

    @property
    def state(self) -> PreviewPanelState:
        return self._state

    @property
    def selected_path(self) -> str | None:
        return self._selected_path

    @property
    def source_version_label(self) -> str:
        return self._source_version_label

    @property
    def status_message(self) -> str:
        return self._status_message

    @property
    def is_reset_camera_enabled(self) -> bool:
        return self._reset_btn.isEnabled()

    @property
    def is_shutdown(self) -> bool:
        return self._is_shutdown

    @property
    def scene(self) -> ModelScene:
        return self._scene

    def has_model(self) -> bool:
        if self._is_shutdown or self._is_closing:
            return False
        return self._scene.has_model()

    def set_service(self, service: VersionControlPort | None) -> None:
        self._service = service

    def set_loader(self, loader: CadLoader) -> None:
        self._loader = loader

    # ------------------------------------------------------------ Preview requests

    def _cancel_in_flight(self) -> None:
        with self._accounting_lock:
            for ev in self._cancel_events.values():
                ev.set()

    def load_historical_file(
        self,
        repo_id: str,
        commit_id: str,
        relative_path: str,
        version_label: str,
        status: str = "",
    ) -> None:
        """Asynchronously prepare, parse, and render a historical STEP/STL file."""
        if self._is_shutdown or self._is_closing:
            return

        if self._service is None:
            self.show_file_selection(relative_path, version_label, status)
            return

        self._cancel_in_flight()
        self._request_seq += 1
        seq = self._request_seq
        self.show_loading(relative_path, version_label)

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._cancel_events[task_id] = cancel_event
            self._active_tasks.add(task_id)

        task = _HistoricalPreviewTask(
            task_id=task_id,
            seq=seq,
            repo_id=repo_id,
            commit_id=commit_id,
            relative_path=relative_path,
            version_label=version_label,
            service=self._service,
            loader=self._loader,
            bridge_ref=weakref.ref(self._bridge),
            cancel_event=cancel_event,
            accounting_lock=self._accounting_lock,
            active_tasks=self._active_tasks,
            cancel_events=self._cancel_events,
            pending_deliveries=self._pending_deliveries,
            next_delivery_id_fn=self._alloc_id_locked,
        )
        try:
            self._pool.start(task)
        except Exception:
            with self._accounting_lock:
                self._active_tasks.discard(task_id)
                self._cancel_events.pop(task_id, None)
            self.show_error(f"无法启动历史模型预览任务：{relative_path}")

    def show_idle(self) -> None:
        """Display the default state when no historical file is selected."""
        if self._is_shutdown or self._is_closing:
            return
        self._cancel_in_flight()
        self._request_seq += 1
        self._scene.clear()
        self._state = "idle"
        self._selected_path = None
        self._source_version_label = ""
        self._status_message = "CAD 文件未选择"

        self._meta_label.setText("在左侧提交历史树或完整快照中点击 STEP/STL 文件")
        self._version_badge.hide()
        self._reset_btn.setEnabled(False)
        self._headline_label.setText("CAD 文件未选择")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        self._detail_label.setText("点击历史提交或完整快照中的 .step / .stp / .stl 文件即可预览。")
        self._hint_label.setText("删除项将自动预览父提交中的最后一份模型。")
        self._viewport_stack.setCurrentIndex(0)

    def show_file_selection(
        self,
        relative_path: str,
        version_label: str,
        status: str = "",
    ) -> None:
        """Display file selection metadata without an attached service."""
        self._state = "selected"
        self._selected_path = relative_path
        self._source_version_label = version_label
        status_cn = _STATUS_TEXT.get(status, status)
        self._status_message = f"已选择 {relative_path}（{version_label}）"

        self._meta_label.setText(relative_path)
        self._version_badge.setText(version_label)
        self._version_badge.show()
        self._reset_btn.setEnabled(False)

        self._headline_label.setText(relative_path)
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #204ca5;")
        detail_parts = [f"来源版本：{version_label}"]
        if status_cn:
            detail_parts.append(f"变更类型：{status_cn}")
        self._detail_label.setText(" · ".join(detail_parts))
        self._hint_label.setText("版本管理服务未连接，无法加载历史三维模型。")
        self._viewport_stack.setCurrentIndex(0)

    def show_loading(self, relative_path: str, version_label: str) -> None:
        self._state = "loading"
        self._selected_path = relative_path
        self._source_version_label = version_label
        self._status_message = f"正在加载 {relative_path}（{version_label}）..."

        self._meta_label.setText(relative_path)
        self._version_badge.setText(version_label)
        self._version_badge.show()
        self._reset_btn.setEnabled(False)

        self._headline_label.setText("正在加载历史模型...")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        self._detail_label.setText(f"{relative_path} · {version_label}")
        self._hint_label.setText("正在准备历史快照并解析 CAD 几何，请稍候。")
        self._viewport_stack.setCurrentIndex(0)

    def show_error(self, message: str) -> None:
        self._scene.clear()
        self._state = "error"
        self._status_message = message
        self._reset_btn.setEnabled(False)

        self._headline_label.setText("无法加载模型预览")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #972d37;")
        self._detail_label.setText(message)
        self._hint_label.setText("左侧提交历史树仍可正常浏览，也可导出该历史版本。")
        self._viewport_stack.setCurrentIndex(0)

    def clear(self) -> None:
        self.show_idle()

    def reset_camera(self) -> None:
        if self._is_shutdown or self._is_closing or not self._scene.has_model():
            return
        self._scene.reset_camera()
        self._render()

    # ------------------------------------------------------------ Worker callbacks

    def _on_task_succeeded(
        self,
        delivery_id: int,
        seq: int,
        relative_path: str,
        version_label: str,
        polydata: vtkPolyData,
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing or seq != self._request_seq:
                del polydata
                return

            try:
                self._scene.set_polydata(polydata)
                self._scene.reset_camera()
            except Exception:
                logger.debug(
                    "Failed to display historical mesh for %s", relative_path, exc_info=True
                )
                msg = f"渲染历史模型失败：{relative_path}"
                self.show_error(msg)
                self.load_failed.emit(relative_path, msg)
                return

            self._selected_path = relative_path
            self._source_version_label = version_label
            self._state = "showing"
            self._status_message = f"{relative_path} · {version_label}"
            self._meta_label.setText(relative_path)
            self._version_badge.setText(version_label)
            self._version_badge.show()
            self._reset_btn.setEnabled(True)
            self._viewport_stack.setCurrentIndex(1)
            self._ensure_vtk_initialized()
            self._render()
            self.load_finished.emit(relative_path, version_label)
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._is_shutdown:
                QTimer.singleShot(0, self._poll_shutdown)

    def _on_task_failed(
        self,
        delivery_id: int,
        seq: int,
        relative_path: str,
        _version_label: str,
        message: str,
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing or seq != self._request_seq:
                return
            self.show_error(message)
            self.load_failed.emit(relative_path, message)
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._is_shutdown:
                QTimer.singleShot(0, self._poll_shutdown)

    # ------------------------------------------------------------ VTK & shutdown

    def _ensure_vtk_initialized(self) -> None:
        if (
            not self._is_shutdown
            and not self._is_closing
            and not self._vtk_initialized
            and self._interactor is not None
            and self.isVisible()
        ):
            self._interactor.Initialize()
            self._vtk_initialized = True

    def _render(self) -> None:
        if (
            self._is_shutdown
            or self._is_closing
            or self._interactor is None
            or not self._vtk_initialized
        ):
            return
        render_window = self._interactor.GetRenderWindow()
        if render_window is not None:
            render_window.Render()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._state == "showing":
            self._ensure_vtk_initialized()
            self._render()

    def begin_shutdown(self) -> None:
        """Start non-blocking drain of preview workers, releases, and VTK resources."""
        if self._is_shutdown or self._is_closing:
            return
        self._is_closing = True
        self._state = "closing"
        self._request_seq += 1
        self._cancel_in_flight()

        if not self._shutdown_timer.isActive():
            self._shutdown_timer.start()
        QTimer.singleShot(0, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        if not self._is_closing or self._is_shutdown:
            return
        if not self._pool.waitForDone(0):
            return
        with self._accounting_lock:
            if self._active_tasks or self._pending_deliveries:
                return

        self._shutdown_timer.stop()
        self._finalize_resources()
        if not self._shutdown_emitted:
            self._shutdown_emitted = True
            self.shutdown_finished.emit()

    def _finalize_resources(self) -> None:
        if self._is_shutdown:
            return
        self._is_shutdown = True
        if self._interactor is not None:
            # Hide QVTK interactor first to prevent late paintEvent WGL context recreation.
            self._interactor.hide()

        for sig, slot in (
            (self._bridge.succeeded, self._on_task_succeeded),
            (self._bridge.failed, self._on_task_failed),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

        with self._accounting_lock:
            self._cancel_events.clear()

        self._scene.clear()
        if self._interactor is not None:
            render_window = self._interactor.GetRenderWindow()
            if render_window is not None:
                render_window.RemoveRenderer(self._scene.renderer)
            self._interactor.Finalize()
            self._interactor = None

        self._vtk_initialized = False
        self._state = "shutdown"

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._is_shutdown and not self._is_closing:
            self._is_closing = True
            self._request_seq += 1
            self._cancel_in_flight()
            self._shutdown_timer.stop()
            self._pool.waitForDone(3000)
            self._finalize_resources()
        super().closeEvent(event)
