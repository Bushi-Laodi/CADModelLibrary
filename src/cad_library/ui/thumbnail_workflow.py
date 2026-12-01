"""Qt workflow orchestrating async CAD thumbnail generation and registration."""

from __future__ import annotations

import logging
import shutil
import threading
import weakref
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal

from cad_library.exceptions import CadLibraryError

if TYPE_CHECKING:
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from cad_library.contracts import ModelServicePort
    from cad_library.core.cad.loader import CadLoader
    from cad_library.core.rendering.thumbnail import ThumbnailRenderer

logger = logging.getLogger(__name__)


class _WorkflowBridge(QObject):
    """Decoupled QObject bridge delivering worker results to the GUI thread."""

    load_succeeded = pyqtSignal(int, int, object, object)  # (delivery_id, model_id, vtkPolyData, cancel_event)
    load_failed = pyqtSignal(int, int, str, object)  # (delivery_id, model_id, message, cancel_event)
    load_cancelled = pyqtSignal(int, int, object)  # (delivery_id, model_id, cancel_event)
    register_succeeded = pyqtSignal(int, int, object)  # (delivery_id, model_id, cancel_event)
    register_failed = pyqtSignal(int, int, str, object)  # (delivery_id, model_id, message, cancel_event)
    register_cancelled = pyqtSignal(int, int, object)  # (delivery_id, model_id, cancel_event)


class _LoadMeshTask(QRunnable):
    """Step 2 (Worker thread): resolve model path (optional) and load vtkPolyData."""

    def __init__(
        self,
        task_id: int,
        model_id: int,
        service: ModelServicePort,
        loader: CadLoader,
        pre_resolved_path: Path | None,
        bridge_ref: weakref.ReferenceType[_WorkflowBridge],
        cancel_event: threading.Event,
        shutdown_event: threading.Event,
        accounting_lock: threading.Lock,
        active_tasks: set[int],
        pending_deliveries: set[int],
        next_id_fn: object,
    ) -> None:
        super().__init__()
        self._task_id = task_id
        self._model_id = model_id
        self._service = service
        self._loader = loader
        self._pre_resolved_path = pre_resolved_path
        self._bridge_ref = bridge_ref
        self._cancel_event = cancel_event
        self._shutdown_event = shutdown_event
        self._accounting_lock = accounting_lock
        self._active_tasks = active_tasks
        self._pending_deliveries = pending_deliveries
        self._next_id_fn = next_id_fn

    def run(self) -> None:
        polydata: object | None = None
        try:
            if self._shutdown_event.is_set():
                return
            if self._cancel_event.is_set():
                self._deliver("load_cancelled", self._model_id, self._cancel_event)
                return

            try:
                source_path = (
                    self._pre_resolved_path
                    if self._pre_resolved_path is not None
                    else self._service.resolve_model_path(self._model_id)
                )
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("load_cancelled", self._model_id, self._cancel_event)
                    return

                polydata = self._loader.load_polydata(source_path)
            except CadLibraryError as exc:
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("load_cancelled", self._model_id, self._cancel_event)
                else:
                    self._deliver(
                        "load_failed", self._model_id, str(exc), self._cancel_event
                    )
                return
            except Exception:
                logger.exception(
                    "Unexpected error loading model %d for thumbnail", self._model_id
                )
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("load_cancelled", self._model_id, self._cancel_event)
                else:
                    self._deliver(
                        "load_failed",
                        self._model_id,
                        f"Failed to load model {self._model_id} for thumbnail.",
                        self._cancel_event,
                    )
                return

            if self._shutdown_event.is_set():
                # Un-delivered VTK mesh discarded directly by worker.
                polydata = None
                return
            if self._cancel_event.is_set():
                polydata = None
                self._deliver("load_cancelled", self._model_id, self._cancel_event)
                return

            self._deliver("load_succeeded", self._model_id, polydata, self._cancel_event)
            polydata = None
        finally:
            polydata = None
            with self._accounting_lock:
                self._active_tasks.discard(self._task_id)

    def _deliver(self, signal_name: str, *args: object) -> None:
        if self._shutdown_event.is_set():
            return
        bridge = self._bridge_ref()
        if bridge is None:
            return
        with self._accounting_lock:
            delivery_id = self._next_id_fn()  # type: ignore[operator]
            self._pending_deliveries.add(delivery_id)
        try:
            getattr(bridge, signal_name).emit(delivery_id, *args)
        except RuntimeError:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)


class _RegisterThumbnailTask(QRunnable):
    """Step 4 (Worker thread): call set_thumbnail and always delete temp PNG."""

    def __init__(
        self,
        task_id: int,
        model_id: int,
        tmp_png: Path,
        service: ModelServicePort,
        bridge_ref: weakref.ReferenceType[_WorkflowBridge],
        cancel_event: threading.Event,
        shutdown_event: threading.Event,
        accounting_lock: threading.Lock,
        active_tasks: set[int],
        pending_deliveries: set[int],
        next_id_fn: object,
    ) -> None:
        super().__init__()
        self._task_id = task_id
        self._model_id = model_id
        self._tmp_png = tmp_png
        self._service = service
        self._bridge_ref = bridge_ref
        self._cancel_event = cancel_event
        self._shutdown_event = shutdown_event
        self._accounting_lock = accounting_lock
        self._active_tasks = active_tasks
        self._pending_deliveries = pending_deliveries
        self._next_id_fn = next_id_fn

    def run(self) -> None:
        try:
            try:
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("register_cancelled", self._model_id, self._cancel_event)
                    return

                self._service.set_thumbnail(self._model_id, self._tmp_png)
            except CadLibraryError as exc:
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("register_cancelled", self._model_id, self._cancel_event)
                else:
                    self._deliver(
                        "register_failed", self._model_id, str(exc), self._cancel_event
                    )
                return
            except Exception:
                logger.exception(
                    "Unexpected error registering thumbnail for model %d", self._model_id
                )
                if self._shutdown_event.is_set():
                    return
                if self._cancel_event.is_set():
                    self._deliver("register_cancelled", self._model_id, self._cancel_event)
                else:
                    self._deliver(
                        "register_failed",
                        self._model_id,
                        f"Failed to register thumbnail for model {self._model_id}.",
                        self._cancel_event,
                    )
                return
            finally:
                # Temp PNG belongs to this task once enqueued; always clean up.
                _unlink_quietly(self._tmp_png)

            if self._shutdown_event.is_set():
                return
            if self._cancel_event.is_set():
                self._deliver("register_cancelled", self._model_id, self._cancel_event)
                return

            self._deliver("register_succeeded", self._model_id, self._cancel_event)
        finally:
            with self._accounting_lock:
                self._active_tasks.discard(self._task_id)

    def _deliver(self, signal_name: str, *args: object) -> None:
        if self._shutdown_event.is_set():
            return
        bridge = self._bridge_ref()
        if bridge is None:
            return
        with self._accounting_lock:
            delivery_id = self._next_id_fn()  # type: ignore[operator]
            self._pending_deliveries.add(delivery_id)
        try:
            getattr(bridge, signal_name).emit(delivery_id, *args)
        except RuntimeError:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)


def _unlink_quietly(path: Path) -> None:
    if not path.exists():
        return
    try:
        path.unlink()
    except OSError:
        logger.warning("Failed to delete temporary thumbnail file: %s", path.name)


class ThumbnailWorkflow(QObject):
    """5-step async workflow for generating and registering CAD thumbnails.

    Thread assignment:
    1. GUI thread: ``request()`` / ``cancel()`` / deduplication state.
    2. Worker thread: ``resolve_model_path()`` (when ``service_thread_safe=True``)
       and ``CadLoader.load_polydata()``.
    3. GUI thread: ``ThumbnailRenderer.render_polydata()`` (OpenGL offscreen context).
    4. Worker thread: ``ModelServicePort.set_thumbnail()`` (when ``service_thread_safe=True``)
       and temporary PNG cleanup in ``finally``.
    5. GUI thread: update deduplication state and emit ``finished`` / ``failed`` / ``cancelled``.

    Failures never delete or modify original CAD model files.
    """

    finished = pyqtSignal(int)
    failed = pyqtSignal(int, str)
    cancelled = pyqtSignal(int)
    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: ModelServicePort,
        renderer: ThumbnailRenderer,
        loader: CadLoader,
        staging_dir: Path,
        *,
        service_thread_safe: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if not isinstance(staging_dir, Path):
            raise TypeError("staging_dir must be a pathlib.Path instance.")

        self._service = service
        self._renderer = renderer
        self._loader = loader
        self._staging_dir = staging_dir
        self._service_thread_safe = service_thread_safe

        self._session_id = uuid4().hex[:12]
        self._tmp_root = staging_dir / "thumbnails-tmp"
        self._session_dir = self._tmp_root / self._session_id

        self._is_closing = False
        self._is_shutdown = False
        self._shutdown_emitted = False
        self._shutdown_event = threading.Event()
        self._in_flight: dict[int, threading.Event] = {}
        self._pending_rerun: set[int] = set()

        self._accounting_lock = threading.Lock()
        self._next_id = 0
        self._active_tasks: set[int] = set()
        self._pending_deliveries: set[int] = set()

        self._thread_pool = QThreadPool(self)
        self._thread_pool.setMaxThreadCount(2)

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(20)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)

        self._bridge = _WorkflowBridge(self)
        self._bridge.load_succeeded.connect(
            self._on_load_succeeded, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.load_failed.connect(
            self._on_load_failed, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.load_cancelled.connect(
            self._on_cancelled, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.register_succeeded.connect(
            self._on_register_succeeded, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.register_failed.connect(
            self._on_register_failed, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.register_cancelled.connect(
            self._on_cancelled, Qt.ConnectionType.QueuedConnection
        )

    def _alloc_id_locked(self) -> int:
        self._next_id += 1
        return self._next_id

    @property
    def session_dir(self) -> Path:
        return self._session_dir

    @property
    def is_shutdown(self) -> bool:
        return self._is_shutdown

    def is_in_flight(self, model_id: int) -> bool:
        return model_id in self._in_flight

    def cleanup_stale_temp_dirs(self) -> int:
        """Remove stale session dirs/files under ``staging_dir/thumbnails-tmp``.

        Requires exclusive library ownership; not called at startup in v1.
        """
        if not self._tmp_root.exists():
            return 0

        removed = 0
        for entry in list(self._tmp_root.iterdir()):
            if entry.name == self._session_id:
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed += 1
            except OSError:
                logger.warning(
                    "Skipped locked stale thumbnail temp entry: %s", entry.name
                )
        return removed

    def request(self, model_id: int, *, force: bool = False) -> None:
        """Schedule thumbnail generation and registration for ``model_id``."""
        if isinstance(model_id, bool) or not isinstance(model_id, int) or model_id <= 0:
            raise ValueError("model_id must be a positive integer.")

        if self._is_shutdown or self._is_closing:
            logger.warning(
                "Ignored thumbnail request for model %d during/after shutdown.", model_id
            )
            return

        if model_id in self._in_flight:
            if force:
                self._pending_rerun.add(model_id)
            return

        cancel_event = threading.Event()
        self._in_flight[model_id] = cancel_event

        pre_resolved_path: Path | None = None
        if not self._service_thread_safe:
            try:
                pre_resolved_path = self._service.resolve_model_path(model_id)
            except CadLibraryError as exc:
                self._finish_request(model_id, cancel_event, "failed", str(exc))
                return
            except Exception:
                logger.exception(
                    "Unexpected error resolving path for model %d", model_id
                )
                self._finish_request(
                    model_id,
                    cancel_event,
                    "failed",
                    f"Failed to resolve path for model {model_id}.",
                )
                return

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            self._active_tasks.add(task_id)

        task = _LoadMeshTask(
            task_id=task_id,
            model_id=model_id,
            service=self._service,
            loader=self._loader,
            pre_resolved_path=pre_resolved_path,
            bridge_ref=weakref.ref(self._bridge),
            cancel_event=cancel_event,
            shutdown_event=self._shutdown_event,
            accounting_lock=self._accounting_lock,
            active_tasks=self._active_tasks,
            pending_deliveries=self._pending_deliveries,
            next_id_fn=self._alloc_id_locked,
        )
        try:
            self._thread_pool.start(task)
        except Exception:
            with self._accounting_lock:
                self._active_tasks.discard(task_id)
            self._in_flight.pop(model_id, None)
            raise

    def cancel(self, model_id: int) -> bool:
        """Request cancellation of an in-flight thumbnail task for ``model_id``."""
        self._pending_rerun.discard(model_id)
        cancel_event = self._in_flight.get(model_id)
        if cancel_event is None:
            return False
        cancel_event.set()
        return True

    def begin_shutdown(self) -> None:
        """Start non-blocking GUI-thread drain and session directory cleanup.

        Idempotent. Emits ``shutdown_finished`` once after all worker tasks,
        queued GUI deliveries, and session temp directory cleanup complete.
        """
        if self._is_shutdown or self._is_closing:
            return

        self._is_closing = True
        self._shutdown_event.set()
        self._pending_rerun.clear()
        for cancel_event in self._in_flight.values():
            cancel_event.set()

        if not self._shutdown_timer.isActive():
            self._shutdown_timer.start()
        QTimer.singleShot(0, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        if not self._is_closing or self._is_shutdown:
            return

        if not self._thread_pool.waitForDone(0):
            return

        with self._accounting_lock:
            if self._active_tasks or self._pending_deliveries:
                return

        if self._session_dir.exists():
            try:
                shutil.rmtree(self._session_dir)
            except OSError:
                logger.warning(
                    "Session thumbnail temp dir busy during closing; will retry: %s",
                    self._session_dir.name,
                )
                return

        self._shutdown_timer.stop()
        self._in_flight.clear()
        self._disconnect_bridge()
        self._is_shutdown = True
        if not self._shutdown_emitted:
            self._shutdown_emitted = True
            self.shutdown_finished.emit()

    def shutdown(self, timeout_ms: int = 5000) -> None:
        """Bounded synchronous shutdown retained for backward compatibility.

        MainWindow busy-close paths must use ``begin_shutdown()`` instead.
        """
        if self._is_shutdown:
            return

        self._is_closing = True
        self._is_shutdown = True
        self._shutdown_event.set()
        self._pending_rerun.clear()
        self._shutdown_timer.stop()
        for cancel_event in self._in_flight.values():
            cancel_event.set()

        self._disconnect_bridge()
        done = self._thread_pool.waitForDone(timeout_ms)
        self._in_flight.clear()

        if not done:
            logger.warning(
                "ThumbnailWorkflow worker pool did not finish within %dms; "
                "deferring session temp cleanup.",
                timeout_ms,
            )
            return

        if self._session_dir.exists():
            try:
                shutil.rmtree(self._session_dir)
            except OSError:
                logger.warning(
                    "Failed to remove session thumbnail temp dir: %s",
                    self._session_dir.name,
                )

    def _disconnect_bridge(self) -> None:
        for sig, slot in (
            (self._bridge.load_succeeded, self._on_load_succeeded),
            (self._bridge.load_failed, self._on_load_failed),
            (self._bridge.load_cancelled, self._on_cancelled),
            (self._bridge.register_succeeded, self._on_register_succeeded),
            (self._bridge.register_failed, self._on_register_failed),
            (self._bridge.register_cancelled, self._on_cancelled),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    def _settle_delivery(self, delivery_id: int) -> None:
        with self._accounting_lock:
            self._pending_deliveries.discard(delivery_id)
        if self._is_closing and not self._is_shutdown:
            QTimer.singleShot(0, self._poll_shutdown)

    def _on_load_succeeded(
        self,
        delivery_id: int,
        model_id: int,
        polydata: vtkPolyData,
        cancel_event: threading.Event,
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing:
                # Explicitly release late VTK mesh on GUI thread; do not render or enqueue.
                del polydata
                self._in_flight.pop(model_id, None)
                return
            if self._in_flight.get(model_id) is not cancel_event:
                del polydata
                return
            if cancel_event.is_set():
                del polydata
                self._finish_request(model_id, cancel_event, "cancelled", "")
                return

            tmp_png: Path | None = None
            try:
                self._session_dir.mkdir(parents=True, exist_ok=True)
                tmp_png = self._session_dir / f"thumb-{uuid4().hex}.png"
                self._renderer.render_polydata(polydata, tmp_png)
            except CadLibraryError as exc:
                if tmp_png is not None:
                    _unlink_quietly(tmp_png)
                self._finish_request(model_id, cancel_event, "failed", str(exc))
                return
            except Exception:
                logger.exception(
                    "Unexpected error rendering thumbnail for model %d", model_id
                )
                if tmp_png is not None:
                    _unlink_quietly(tmp_png)
                self._finish_request(
                    model_id,
                    cancel_event,
                    "failed",
                    f"Failed to render thumbnail for model {model_id}.",
                )
                return
            finally:
                del polydata

            if self._is_closing or self._is_shutdown:
                _unlink_quietly(tmp_png)
                self._in_flight.pop(model_id, None)
                return
            if cancel_event.is_set():
                _unlink_quietly(tmp_png)
                self._finish_request(model_id, cancel_event, "cancelled", "")
                return

            if not self._service_thread_safe:
                try:
                    self._service.set_thumbnail(model_id, tmp_png)
                except CadLibraryError as exc:
                    self._finish_request(model_id, cancel_event, "failed", str(exc))
                    return
                except Exception:
                    logger.exception(
                        "Unexpected error registering thumbnail for model %d", model_id
                    )
                    self._finish_request(
                        model_id,
                        cancel_event,
                        "failed",
                        f"Failed to register thumbnail for model {model_id}.",
                    )
                    return
                finally:
                    _unlink_quietly(tmp_png)
                self._finish_request(model_id, cancel_event, "finished", "")
                return

            with self._accounting_lock:
                task_id = self._alloc_id_locked()
                self._active_tasks.add(task_id)

            reg_task = _RegisterThumbnailTask(
                task_id=task_id,
                model_id=model_id,
                tmp_png=tmp_png,
                service=self._service,
                bridge_ref=weakref.ref(self._bridge),
                cancel_event=cancel_event,
                shutdown_event=self._shutdown_event,
                accounting_lock=self._accounting_lock,
                active_tasks=self._active_tasks,
                pending_deliveries=self._pending_deliveries,
                next_id_fn=self._alloc_id_locked,
            )
            try:
                self._thread_pool.start(reg_task)
            except Exception:
                with self._accounting_lock:
                    self._active_tasks.discard(task_id)
                _unlink_quietly(tmp_png)
                self._finish_request(
                    model_id,
                    cancel_event,
                    "failed",
                    f"Failed to schedule thumbnail registration for model {model_id}.",
                )
        finally:
            self._settle_delivery(delivery_id)

    def _on_load_failed(
        self,
        delivery_id: int,
        model_id: int,
        message: str,
        cancel_event: threading.Event,
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing:
                self._in_flight.pop(model_id, None)
                return
            self._finish_request(model_id, cancel_event, "failed", message)
        finally:
            self._settle_delivery(delivery_id)

    def _on_register_succeeded(
        self, delivery_id: int, model_id: int, cancel_event: threading.Event
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing:
                self._in_flight.pop(model_id, None)
                return
            self._finish_request(model_id, cancel_event, "finished", "")
        finally:
            self._settle_delivery(delivery_id)

    def _on_register_failed(
        self,
        delivery_id: int,
        model_id: int,
        message: str,
        cancel_event: threading.Event,
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing:
                self._in_flight.pop(model_id, None)
                return
            self._finish_request(model_id, cancel_event, "failed", message)
        finally:
            self._settle_delivery(delivery_id)

    def _on_cancelled(
        self, delivery_id: int, model_id: int, cancel_event: threading.Event
    ) -> None:
        try:
            if self._is_shutdown or self._is_closing:
                self._in_flight.pop(model_id, None)
                return
            self._finish_request(model_id, cancel_event, "cancelled", "")
        finally:
            self._settle_delivery(delivery_id)

    def _finish_request(
        self,
        model_id: int,
        cancel_event: threading.Event,
        outcome: str,
        message: str,
    ) -> None:
        if self._in_flight.get(model_id) is not cancel_event:
            return

        self._in_flight.pop(model_id, None)
        should_rerun = (
            model_id in self._pending_rerun
            and not self._is_shutdown
            and not self._is_closing
        )
        self._pending_rerun.discard(model_id)

        if outcome == "finished":
            self.finished.emit(model_id)
        elif outcome == "cancelled":
            self.cancelled.emit(model_id)
        else:
            self.failed.emit(model_id, message)

        if should_rerun and not self._is_shutdown and not self._is_closing:
            self.request(model_id)
