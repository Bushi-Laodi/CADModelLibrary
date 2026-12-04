"""Frontend coordination layer for P6 project version control.

Runs synchronous ``VersionControlPort`` calls on a dedicated ``QThreadPool``
and delivers results back to the GUI thread via queued Qt signals, suppressing
stale responses when the user switches projects or refreshes the list.
"""

from __future__ import annotations

import logging
import threading
import weakref
from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal

from cad_library.contracts import (
    CommitDetail,
    CommitRecord,
    ProjectRecord,
    VersionControlPort,
)
from cad_library.exceptions import CadLibraryError, VersionControlError

logger = logging.getLogger(__name__)


class _ControllerBridge(QObject):
    """Decoupled QObject bridge delivering worker thread results to the GUI thread."""

    completed = pyqtSignal(int, int, str, object, object, object)
    # (delivery_id, job_id, kind, context, result, error)


class _ControllerTask(QRunnable):
    """Background worker executing a single VersionControlPort call."""

    def __init__(
        self,
        job_id: int,
        kind: str,
        context: object,
        fn: Callable[[], Any],
        bridge_ref: weakref.ReferenceType[_ControllerBridge],
        accounting_lock: threading.Lock,
        active_jobs: dict[int, str],
        pending_deliveries: set[int],
        next_delivery_id_fn: Callable[[], int],
    ) -> None:
        super().__init__()
        self._job_id = job_id
        self._kind = kind
        self._context = context
        self._fn = fn
        self._bridge_ref = bridge_ref
        self._accounting_lock = accounting_lock
        self._active_jobs = active_jobs
        self._pending_deliveries = pending_deliveries
        self._next_delivery_id_fn = next_delivery_id_fn

    def run(self) -> None:
        result: Any = None
        error: Exception | None = None
        try:
            try:
                result = self._fn()
            except Exception as exc:
                error = exc
                if not isinstance(exc, CadLibraryError):
                    logger.exception("Unexpected error in P6 job %s", self._kind)

            bridge = self._bridge_ref()
            if bridge is None:
                return

            with self._accounting_lock:
                delivery_id = self._next_delivery_id_fn()
                self._pending_deliveries.add(delivery_id)
            try:
                bridge.completed.emit(
                    delivery_id, self._job_id, self._kind, self._context, result, error
                )
            except RuntimeError:
                with self._accounting_lock:
                    self._pending_deliveries.discard(delivery_id)
        finally:
            result = None
            with self._accounting_lock:
                self._active_jobs.pop(self._job_id, None)


def format_vc_error(error: Exception) -> str:
    """Convert a VersionControlError or unexpected exception into a display message."""
    if isinstance(error, VersionControlError):
        return error.message or f"操作失败（{error.code}）"
    if isinstance(error, CadLibraryError):
        return str(error)
    return "操作失败，请稍后重试或查看日志。"


class VersionControlController(QObject):
    """Coordinates P6 project listing, project viewing, history, and commit details.

    All public methods and emitted signals execute on the GUI thread. Does not
    depend on any private internals of P5 ``MainWindow``.
    """

    projects_loading = pyqtSignal()
    projects_loaded = pyqtSignal(object)  # list[ProjectRecord]
    projects_failed = pyqtSignal(str)

    project_loading = pyqtSignal(str)  # repo_id
    project_loaded = pyqtSignal(object)  # ProjectRecord
    project_failed = pyqtSignal(str, str)  # (repo_id, message)

    history_loading = pyqtSignal(str)  # repo_id
    history_loaded = pyqtSignal(str, object)  # (repo_id, list[CommitRecord])
    history_failed = pyqtSignal(str, str)  # (repo_id, message)

    commit_detail_loading = pyqtSignal(str, str)  # (repo_id, commit_id)
    commit_detail_loaded = pyqtSignal(str, str, object)  # (repo_id, commit_id, CommitDetail)
    commit_detail_failed = pyqtSignal(str, str, str)  # (repo_id, commit_id, message)

    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: VersionControlPort,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service

        self._active_repo_id: str | None = None
        self._projects_seq: int = 0
        self._project_seq: int = 0
        self._detail_cache: dict[tuple[str, str], CommitDetail] = {}
        self._detail_in_flight: set[tuple[str, str]] = set()

        self._is_closing: bool = False
        self._is_shutdown: bool = False
        self._shutdown_emitted: bool = False

        self._accounting_lock = threading.Lock()
        self._next_id: int = 0
        self._active_jobs: dict[int, str] = {}
        self._pending_deliveries: set[int] = set()

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(4)

        self._bridge = _ControllerBridge(self)
        self._bridge.completed.connect(
            self._on_job_completed, Qt.ConnectionType.QueuedConnection
        )

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(20)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)

    def _alloc_id_locked(self) -> int:
        self._next_id += 1
        return self._next_id

    @property
    def active_repo_id(self) -> str | None:
        return self._active_repo_id

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def is_shutdown(self) -> bool:
        return self._is_shutdown

    def get_cached_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail | None:
        return self._detail_cache.get((repo_id, commit_id))

    # ------------------------------------------------------------ Async commands

    def _submit(
        self, kind: str, fn: Callable[[], Any], context: object = None
    ) -> int | None:
        if self._is_closing or self._is_shutdown:
            return None

        with self._accounting_lock:
            job_id = self._alloc_id_locked()
            self._active_jobs[job_id] = kind

        task = _ControllerTask(
            job_id=job_id,
            kind=kind,
            context=context,
            fn=fn,
            bridge_ref=weakref.ref(self._bridge),
            accounting_lock=self._accounting_lock,
            active_jobs=self._active_jobs,
            pending_deliveries=self._pending_deliveries,
            next_delivery_id_fn=self._alloc_id_locked,
        )
        try:
            self._pool.start(task)
        except Exception:
            with self._accounting_lock:
                self._active_jobs.pop(job_id, None)
            logger.exception("Failed to submit P6 worker job: %s", kind)
            return None
        return job_id

    def load_projects(self) -> None:
        """Asynchronously load the list of version-controlled projects."""
        if self._is_closing or self._is_shutdown:
            return
        self._projects_seq += 1
        seq = self._projects_seq
        self.projects_loading.emit()
        self._submit("list_projects", self._service.list_projects, seq)

    def open_project(self, repo_id: str) -> None:
        """Select a project and asynchronously fetch its metadata and commit history."""
        if self._is_closing or self._is_shutdown:
            return
        self._active_repo_id = repo_id
        self._project_seq += 1
        seq = self._project_seq
        self._detail_in_flight.clear()

        self.project_loading.emit(repo_id)
        self.history_loading.emit(repo_id)

        self._submit(
            "get_project",
            lambda rid=repo_id: self._service.get_project(rid),
            (seq, repo_id),
        )
        self._submit(
            "get_history",
            lambda rid=repo_id: self._service.get_history(rid),
            (seq, repo_id),
        )

    def leave_project(self) -> None:
        """Leave the active project page and invalidate in-flight project requests."""
        self._active_repo_id = None
        self._project_seq += 1
        self._detail_in_flight.clear()

    def load_commit_detail(
        self, repo_id: str, commit_id: str, *, force: bool = False
    ) -> None:
        """Fetch commit file changes on demand, reusing cached results by default."""
        if self._is_closing or self._is_shutdown:
            return
        if repo_id != self._active_repo_id:
            return

        cache_key = (repo_id, commit_id)
        if not force and cache_key in self._detail_cache:
            self.commit_detail_loaded.emit(repo_id, commit_id, self._detail_cache[cache_key])
            return

        if cache_key in self._detail_in_flight:
            return

        self._detail_in_flight.add(cache_key)
        seq = self._project_seq
        self.commit_detail_loading.emit(repo_id, commit_id)
        self._submit(
            "get_commit_detail",
            lambda rid=repo_id, cid=commit_id: self._service.get_commit_detail(rid, cid),
            (seq, repo_id, commit_id),
        )

    # ------------------------------------------------------------ Result handler

    def _on_job_completed(
        self,
        delivery_id: int,
        _job_id: int,
        kind: str,
        context: Any,
        result: Any,
        error: Exception | None,
    ) -> None:
        try:
            if self._is_closing or self._is_shutdown:
                return

            if kind == "list_projects":
                seq: int = context
                if seq != self._projects_seq:
                    return
                if error is not None:
                    self.projects_failed.emit(format_vc_error(error))
                else:
                    records: list[ProjectRecord] = list(result)
                    self.projects_loaded.emit(records)
                return

            if kind == "get_project":
                seq, repo_id = context
                if seq != self._project_seq or repo_id != self._active_repo_id:
                    return
                if error is not None:
                    self.project_failed.emit(repo_id, format_vc_error(error))
                else:
                    self.project_loaded.emit(result)
                return

            if kind == "get_history":
                seq, repo_id = context
                if seq != self._project_seq or repo_id != self._active_repo_id:
                    return
                if error is not None:
                    self.history_failed.emit(repo_id, format_vc_error(error))
                else:
                    commits: list[CommitRecord] = sorted(
                        result, key=lambda c: c.version_number, reverse=True
                    )
                    self.history_loaded.emit(repo_id, commits)
                return

            if kind == "get_commit_detail":
                seq, repo_id, commit_id = context
                self._detail_in_flight.discard((repo_id, commit_id))
                if seq != self._project_seq or repo_id != self._active_repo_id:
                    return
                if error is not None:
                    self.commit_detail_failed.emit(repo_id, commit_id, format_vc_error(error))
                else:
                    detail: CommitDetail = result
                    self._detail_cache[(repo_id, commit_id)] = detail
                    self.commit_detail_loaded.emit(repo_id, commit_id, detail)
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._is_shutdown:
                QTimer.singleShot(0, self._poll_shutdown)

    # ------------------------------------------------------------ Shutdown drain

    def begin_shutdown(self) -> None:
        """Start non-blocking drain of all P6 background workers and queued deliveries."""
        if self._is_shutdown or self._is_closing:
            return
        self._is_closing = True
        self._projects_seq += 1
        self._project_seq += 1
        self._active_repo_id = None
        self._detail_in_flight.clear()

        if not self._shutdown_timer.isActive():
            self._shutdown_timer.start()
        QTimer.singleShot(0, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        if not self._is_closing or self._is_shutdown:
            return
        if not self._pool.waitForDone(0):
            return
        with self._accounting_lock:
            if self._active_jobs or self._pending_deliveries:
                return

        self._shutdown_timer.stop()
        try:
            self._bridge.completed.disconnect(self._on_job_completed)
        except TypeError:
            pass
        self._detail_cache.clear()
        self._is_shutdown = True
        if not self._shutdown_emitted:
            self._shutdown_emitted = True
            self.shutdown_finished.emit()
