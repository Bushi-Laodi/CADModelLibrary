"""PyQt6 3D model preview widget embedding VTK via QVTKRenderWindowInteractor."""

from __future__ import annotations

import logging
import threading
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QShowEvent
from PyQt6.QtWidgets import QLabel, QVBoxLayout, QWidget

import vtkmodules.qt

vtkmodules.qt.PyQtImpl = "PyQt6"

from vtkmodules.qt.QVTKRenderWindowInteractor import QVTKRenderWindowInteractor  # noqa: E402
from vtkmodules.vtkInteractionStyle import vtkInteractorStyleTrackballCamera  # noqa: E402

from cad_library.core.rendering.scene import ModelScene, SceneStyle  # noqa: E402
from cad_library.core.rendering.vtk_setup import ensure_vtk_rendering  # noqa: E402
from cad_library.exceptions import CadLibraryError  # noqa: E402

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from cad_library.core.cad.loader import CadLoader

logger = logging.getLogger(__name__)

PreviewState = Literal["idle", "loading", "showing", "error", "shutdown"]


class _SignalBridge(QObject):
    """Decoupled QObject bridge delivering worker thread results to the GUI thread."""

    succeeded = pyqtSignal(int, object, object)  # (seq, Path, vtkPolyData)
    failed = pyqtSignal(int, object, str)  # (seq, Path, user_message)


class _PreviewLoadTask(QRunnable):
    """Worker task that loads CAD files into vtkPolyData off the GUI thread."""

    def __init__(
        self,
        seq: int,
        source: Path,
        loader: CadLoader,
        bridge_ref: weakref.ReferenceType[_SignalBridge],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self._seq = seq
        self._source = source
        self._loader = loader
        self._bridge_ref = bridge_ref
        self._cancel_event = cancel_event

    def run(self) -> None:
        if self._cancel_event.is_set():
            return

        try:
            polydata = self._loader.load_polydata(self._source)
        except CadLibraryError as exc:
            self._emit_failed(str(exc))
            return
        except Exception:
            logger.exception("Unexpected error loading CAD preview: %s", self._source.name)
            self._emit_failed(f"Failed to load model: {self._source.name}")
            return

        if self._cancel_event.is_set():
            return

        bridge = self._bridge_ref()
        if bridge is None:
            return
        try:
            bridge.succeeded.emit(self._seq, self._source, polydata)
        except RuntimeError:
            # Qt C++ bridge object was already destroyed during widget shutdown.
            return

    def _emit_failed(self, message: str) -> None:
        if self._cancel_event.is_set():
            return
        bridge = self._bridge_ref()
        if bridge is None:
            return
        try:
            bridge.failed.emit(self._seq, self._source, message)
        except RuntimeError:
            return


class ModelPreviewWidget(QWidget):
    """Interactive PyQt6 3D preview widget backed by VTK and ModelScene.

    All public methods and Qt signals execute on the GUI thread. File parsing
    and OCP-to-VTK conversion run on a dedicated QThreadPool worker thread.
    """

    load_finished = pyqtSignal(Path)
    load_failed = pyqtSignal(Path, str)
    status_changed = pyqtSignal(str)

    def __init__(
        self,
        loader: CadLoader,
        parent: QWidget | None = None,
        style: SceneStyle = SceneStyle(),
    ) -> None:
        super().__init__(parent)
        ensure_vtk_rendering()

        self._loader = loader
        self._scene = ModelScene(style)
        self._state: PreviewState = "idle"
        self._status_text: str = ""
        self._current_source: Path | None = None
        self._request_seq: int = 0
        self._is_shutdown: bool = False
        self._vtk_initialized: bool = False
        self._cancel_event = threading.Event()

        self._thread_pool = QThreadPool(self)
        self._thread_pool.setMaxThreadCount(2)

        self._bridge = _SignalBridge(self)
        self._bridge.succeeded.connect(
            self._on_task_succeeded, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.failed.connect(
            self._on_task_failed, Qt.ConnectionType.QueuedConnection
        )

        self._interactor: QVTKRenderWindowInteractor | None = QVTKRenderWindowInteractor(
            self
        )
        render_window = self._interactor.GetRenderWindow()
        render_window.AddRenderer(self._scene.renderer)
        self._interactor.SetInteractorStyle(vtkInteractorStyleTrackballCamera())

        self._status_label = QLabel(self)
        self._status_label.setWordWrap(True)
        self._status_label.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._interactor, stretch=1)
        layout.addWidget(self._status_label, stretch=0)

    @property
    def state(self) -> PreviewState:
        return self._state

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def current_source(self) -> Path | None:
        return self._current_source

    @property
    def scene(self) -> ModelScene:
        return self._scene

    def has_model(self) -> bool:
        if self._is_shutdown:
            return False
        return self._scene.has_model()

    def set_polydata(self, polydata: vtkPolyData) -> None:
        """Display an in-memory vtkPolyData directly on the GUI thread."""
        if self._is_shutdown:
            raise RuntimeError("ModelPreviewWidget has already been shut down.")

        # Invalidate any in-flight async file loads.
        self._request_seq += 1
        self._current_source = None
        self._scene.set_polydata(polydata)
        self._scene.reset_camera()
        self._set_status("showing", "")
        self._render()

    def load_model(self, source: Path) -> None:
        """Asynchronously load and display a STEP or STL file."""
        if not isinstance(source, Path):
            raise TypeError("source must be a pathlib.Path instance.")
        if self._is_shutdown:
            raise RuntimeError("ModelPreviewWidget has already been shut down.")

        self._request_seq += 1
        seq = self._request_seq
        self._set_status("loading", f"Loading {source.name}...")

        task = _PreviewLoadTask(
            seq=seq,
            source=source,
            loader=self._loader,
            bridge_ref=weakref.ref(self._bridge),
            cancel_event=self._cancel_event,
        )
        self._thread_pool.start(task)

    def clear(self) -> None:
        """Cancel pending loads, remove the active model, and reset to idle."""
        if self._is_shutdown:
            return

        self._request_seq += 1
        self._current_source = None
        self._scene.clear()
        self._set_status("idle", "")
        self._render()

    def reset_camera(self) -> None:
        """Reset camera framing to the default viewing angle."""
        if self._is_shutdown:
            return

        self._scene.reset_camera()
        self._render()

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """Idempotently cancel async work and release VTK/OpenGL resources."""
        if self._is_shutdown:
            return

        self._is_shutdown = True
        self._cancel_event.set()
        self._request_seq += 1
        self._current_source = None

        try:
            self._bridge.succeeded.disconnect(self._on_task_succeeded)
        except TypeError:
            pass
        try:
            self._bridge.failed.disconnect(self._on_task_failed)
        except TypeError:
            pass

        finished = self._thread_pool.waitForDone(timeout_ms)
        if not finished:
            logger.warning(
                "ModelPreviewWidget worker pool did not finish within %dms.", timeout_ms
            )

        self._scene.clear()
        if self._interactor is not None:
            render_window = self._interactor.GetRenderWindow()
            if render_window is not None:
                render_window.RemoveRenderer(self._scene.renderer)
            self._interactor.Finalize()
            self._interactor = None

        self._vtk_initialized = False
        self._set_status("shutdown", "")

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._is_shutdown and not self._vtk_initialized and self._interactor is not None:
            self._interactor.Initialize()
            self._vtk_initialized = True
            self._render()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.shutdown()
        super().closeEvent(event)

    def _on_task_succeeded(self, seq: int, source: Path, polydata: vtkPolyData) -> None:
        if self._is_shutdown or seq != self._request_seq:
            return

        try:
            self._scene.set_polydata(polydata)
            self._scene.reset_camera()
        except Exception as exc:
            logger.debug("Failed to display loaded mesh for %s", source.name, exc_info=True)
            self._scene.clear()
            self._current_source = None
            msg = f"Failed to render model: {source.name}"
            self._set_status("error", msg)
            self._render()
            self.load_failed.emit(source, msg)
            return

        self._current_source = source
        self._set_status("showing", "")
        self._render()
        self.load_finished.emit(source)

    def _on_task_failed(self, seq: int, source: Path, message: str) -> None:
        if self._is_shutdown or seq != self._request_seq:
            return

        self._scene.clear()
        self._current_source = None
        self._set_status("error", message)
        self._render()
        self.load_failed.emit(source, message)

    def _set_status(self, state: PreviewState, text: str) -> None:
        self._state = state
        self._status_text = text
        self._status_label.setText(text)
        if text:
            self._status_label.show()
        else:
            self._status_label.hide()
        self.status_changed.emit(text)

    def _render(self) -> None:
        if self._is_shutdown or self._interactor is None:
            return
        if not self._vtk_initialized:
            return
        render_window = self._interactor.GetRenderWindow()
        if render_window is not None:
            render_window.Render()
