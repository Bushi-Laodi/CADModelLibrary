"""Frontend coordination layer for P6 project version control.

Runs synchronous ``VersionControlPort`` calls on a dedicated ``QThreadPool``
and delivers results and throttled progress back to the GUI thread via queued
Qt signals, filtering stale responses by page generation, repository ID,
configuration generation, and task ID while always settling worker accounting.
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal

from cad_library.contracts import (
    ChangePreview,
    CommitDetail,
    CommitRecord,
    ExportResult,
    FileType,
    ProjectRecord,
    SnapshotFile,
    TaskProgress,
    VerifyReport,
    VersionControlPort,
)
from cad_library.exceptions import CadLibraryError, VersionControlError

logger = logging.getLogger(__name__)

PROGRESS_BAR_MAX = 1000
_PROGRESS_THROTTLE_SECONDS = 0.05


def map_progress_to_bar(progress: TaskProgress) -> tuple[int, int]:
    """Map ``TaskProgress`` safely to ``QProgressBar`` ``(value, maximum)``.

    - ``total is None`` -> ``(0, 0)`` (indeterminate progress bar).
    - ``total == 0`` -> ``(PROGRESS_BAR_MAX, PROGRESS_BAR_MAX)`` (empty manifest,
      no division by zero; paired with ``无受管文件`` text).
    - ``total > 0`` -> proportional value in ``0..1000`` so 64-bit byte counts
      never overflow ``QProgressBar``'s 32-bit int parameters.
    """
    if progress.total is None or progress.total < 0:
        return (0, 0)
    if progress.total == 0:
        return (PROGRESS_BAR_MAX, PROGRESS_BAR_MAX)
    clamped = max(0, min(progress.completed, progress.total))
    scaled = int((clamped * PROGRESS_BAR_MAX) // progress.total)
    return (max(0, min(PROGRESS_BAR_MAX, scaled)), PROGRESS_BAR_MAX)


def format_progress_text(progress: TaskProgress) -> str:
    """Format a user-facing progress caption from ``TaskProgress``."""
    phase = progress.phase or "正在处理"
    if progress.total is None or progress.total < 0:
        if progress.completed > 0:
            unit_label = "个文件" if progress.unit == "files" else "字节"
            return f"{phase}（已处理 {progress.completed} {unit_label}）..."
        return f"{phase}..."

    if progress.total == 0:
        return f"{phase}（无受管文件）"

    if progress.unit == "bytes":
        pct = int((max(0, min(progress.completed, progress.total)) * 100) // progress.total)
        return f"{phase}（{pct}%）"
    return f"{phase}（{progress.completed} / {progress.total} 个文件）"


class WorkerTask:
    """Frontend ``TaskContext`` adapter with independent cancel Event & throttling.

    Structurally satisfies ``cad_library.contracts.TaskContext``. High-frequency
    progress updates within the same phase are coalesced/throttled, while phase
    transitions, total changes, and completion events are always delivered.
    """

    def __init__(
        self,
        task_id: int,
        cancel_event: threading.Event,
        emit_progress: Callable[[int, TaskProgress], None],
        *,
        throttle_seconds: float = _PROGRESS_THROTTLE_SECONDS,
    ) -> None:
        self._task_id = task_id
        self._cancel_event = cancel_event
        self._emit_progress = emit_progress
        self._throttle_seconds = throttle_seconds
        self._lock = threading.Lock()
        self._last_emit_time: float = 0.0
        self._last_phase: str | None = None
        self._last_total: int | None = -1
        self._pending: TaskProgress | None = None

    @property
    def task_id(self) -> int:
        return self._task_id

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def report_progress(self, progress: TaskProgress) -> None:
        now = time.monotonic()
        should_emit = False
        with self._lock:
            phase_changed = progress.phase != self._last_phase
            total_changed = progress.total != self._last_total
            is_complete = (
                progress.total is not None
                and progress.total >= 0
                and progress.completed >= progress.total
            )
            elapsed = now - self._last_emit_time
            if (
                phase_changed
                or total_changed
                or is_complete
                or self._last_phase is None
                or elapsed >= self._throttle_seconds
            ):
                should_emit = True
                self._last_emit_time = now
                self._last_phase = progress.phase
                self._last_total = progress.total
                self._pending = None
            else:
                self._pending = progress

        if should_emit:
            self._emit_progress(self._task_id, progress)

    def flush_pending(self) -> None:
        """Emit any final coalesced progress update before task completion."""
        with self._lock:
            pending = self._pending
            self._pending = None
            if pending is not None:
                self._last_emit_time = time.monotonic()
                self._last_phase = pending.phase
                self._last_total = pending.total
        if pending is not None:
            self._emit_progress(self._task_id, pending)


class _ControllerBridge(QObject):
    """Decoupled QObject bridge delivering worker thread results to the GUI thread."""

    completed = pyqtSignal(int, int, str, object, object, object)
    # (delivery_id, job_id, kind, context, result, error)
    progress = pyqtSignal(int, int, str, object, object)
    # (delivery_id, task_id, kind, context, TaskProgress)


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
        worker_task: WorkerTask | None = None,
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
        self._worker_task = worker_task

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
            finally:
                if self._worker_task is not None and error is None:
                    self._worker_task.flush_pending()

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
    """Coordinates P6 project listing, registration, configuration, scanning, and history.

    All public methods and emitted signals execute on the GUI thread. Enforces
    per-repository mutual exclusion between scan and file-type config tasks.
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

    # P6.2 signals
    file_types_loaded = pyqtSignal(object)  # tuple[FileType, ...]
    file_types_failed = pyqtSignal(str)

    register_started = pyqtSignal(int)  # task_id
    register_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    register_succeeded = pyqtSignal(int, object, bool)  # (task_id, CommitRecord, origin_still_active)
    register_failed = pyqtSignal(int, str, str)  # (task_id, error_code, message)
    register_cancelled = pyqtSignal(int)  # task_id

    file_types_update_started = pyqtSignal(str)  # repo_id
    file_types_updated = pyqtSignal(str, object, int)  # (repo_id, ProjectRecord, config_gen)
    file_types_update_failed = pyqtSignal(str, str)  # (repo_id, message)

    scan_started = pyqtSignal(int, str)  # (task_id, repo_id)
    scan_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    scan_succeeded = pyqtSignal(int, str, object)  # (task_id, repo_id, ChangePreview)
    scan_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, error_code, message)
    scan_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)
    scan_settled = pyqtSignal(int, str)  # (task_id, repo_id) emitted when stale scan ends

    # P6.3 signals
    commit_started = pyqtSignal(int, str)  # (task_id, repo_id)
    commit_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    commit_succeeded = pyqtSignal(int, str, object, bool)
    # (task_id, repo_id, CommitRecord, origin_still_active)
    commit_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, error_code, message)
    commit_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)

    snapshot_loading = pyqtSignal(str, str)  # (repo_id, commit_id)
    snapshot_loaded = pyqtSignal(str, str, object)  # (repo_id, commit_id, tuple[SnapshotFile, ...])
    snapshot_failed = pyqtSignal(str, str, str)  # (repo_id, commit_id, message)

    # P6.4 signals
    compare_started = pyqtSignal(int, str)  # (task_id, repo_id)
    compare_succeeded = pyqtSignal(int, str, str, str, object)
    # (task_id, repo_id, base_commit_id, target_commit_id, tuple[FileChange, ...])
    compare_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, error_code, message)
    compare_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)

    # P6.5 signals
    export_started = pyqtSignal(int, str, str)  # (task_id, repo_id, commit_id)
    export_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    export_succeeded = pyqtSignal(int, str, str, object)  # (task_id, repo_id, commit_id, ExportResult)
    export_failed = pyqtSignal(int, str, str, str, str)
    # (task_id, repo_id, commit_id, error_code, message)
    export_cancelled = pyqtSignal(int, str, str)  # (task_id, repo_id, commit_id)

    # P6.6 signals
    rebind_preview_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    rebind_preview_succeeded = pyqtSignal(int, str, object)  # (task_id, repo_id, ChangePreview)
    rebind_preview_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, code, message)
    rebind_preview_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)

    rebind_confirm_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    rebind_confirm_succeeded = pyqtSignal(int, str, object, bool)
    # (task_id, repo_id, ProjectRecord, origin_still_active)
    rebind_confirm_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, code, message)
    rebind_confirm_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)

    verify_progress = pyqtSignal(int, object)  # (task_id, TaskProgress)
    verify_succeeded = pyqtSignal(int, str, object)  # (task_id, repo_id, VerifyReport)
    verify_failed = pyqtSignal(int, str, str, str)  # (task_id, repo_id, code, message)
    verify_cancelled = pyqtSignal(int, str)  # (task_id, repo_id)

    repo_busy_changed = pyqtSignal(str, bool)  # (repo_id, is_busy)
    task_cancelling = pyqtSignal(int)  # task_id

    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: VersionControlPort,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service

        self._active_repo_id: str | None = None
        self._page_gen: int = 0
        self._projects_seq: int = 0
        self._project_seq: int = 0
        self._config_generations: dict[str, int] = {}
        self._active_scan_task_id: int | None = None
        self._active_commit_task_id: int | None = None
        self._active_compare_task_id: int | None = None
        self._active_export_task_id: int | None = None
        self._active_rebind_task_id: int | None = None
        self._active_verify_task_id: int | None = None
        self._active_register_task_id: int | None = None
        self._snapshot_seq: int = 0
        self._compare_seq: int = 0
        self._repo_busy_ops: dict[str, str] = {}  # repo_id -> "scan" | "config" | "commit"
        self._file_types_cache: tuple[FileType, ...] | None = None

        self._detail_cache: dict[tuple[str, str], CommitDetail] = {}
        self._detail_in_flight: set[tuple[str, str]] = set()

        self._is_closing: bool = False
        self._is_shutdown: bool = False
        self._shutdown_emitted: bool = False

        self._accounting_lock = threading.Lock()
        self._next_id: int = 0
        self._active_jobs: dict[int, str] = {}
        self._pending_deliveries: set[int] = set()
        self._task_cancel_events: dict[int, threading.Event] = {}

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(4)

        self._bridge = _ControllerBridge(self)
        self._bridge.completed.connect(
            self._on_job_completed, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.progress.connect(
            self._on_job_progress, Qt.ConnectionType.QueuedConnection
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
    def page_generation(self) -> int:
        return self._page_gen

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def is_shutdown(self) -> bool:
        return self._is_shutdown

    def is_repo_busy(self, repo_id: str) -> bool:
        return repo_id in self._repo_busy_ops

    def config_generation(self, repo_id: str) -> int:
        return self._config_generations.get(repo_id, 0)

    def get_cached_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail | None:
        return self._detail_cache.get((repo_id, commit_id))

    def get_cached_file_types(self) -> tuple[FileType, ...] | None:
        return self._file_types_cache

    def _mark_repo_busy(self, repo_id: str, op: str) -> None:
        self._repo_busy_ops[repo_id] = op
        self.repo_busy_changed.emit(repo_id, True)

    def _clear_repo_busy(self, repo_id: str, op: str) -> None:
        if self._repo_busy_ops.get(repo_id) == op:
            del self._repo_busy_ops[repo_id]
            self.repo_busy_changed.emit(repo_id, False)

    # ------------------------------------------------------------ Async commands

    def _submit(
        self,
        kind: str,
        fn: Callable[[], Any],
        context: object = None,
        *,
        job_id: int | None = None,
        worker_task: WorkerTask | None = None,
    ) -> int | None:
        if self._is_closing or self._is_shutdown:
            return None

        with self._accounting_lock:
            assigned_id = job_id if job_id is not None else self._alloc_id_locked()
            self._active_jobs[assigned_id] = kind

        task = _ControllerTask(
            job_id=assigned_id,
            kind=kind,
            context=context,
            fn=fn,
            bridge_ref=weakref.ref(self._bridge),
            accounting_lock=self._accounting_lock,
            active_jobs=self._active_jobs,
            pending_deliveries=self._pending_deliveries,
            next_delivery_id_fn=self._alloc_id_locked,
            worker_task=worker_task,
        )
        try:
            self._pool.start(task)
        except Exception:
            with self._accounting_lock:
                self._active_jobs.pop(assigned_id, None)
            logger.exception("Failed to submit P6 worker job: %s", kind)
            return None
        return assigned_id

    def _make_progress_emitter(
        self, kind: str, context: object
    ) -> Callable[[int, TaskProgress], None]:
        bridge_ref = weakref.ref(self._bridge)
        lock = self._accounting_lock
        pending = self._pending_deliveries
        alloc = self._alloc_id_locked

        def _emit(task_id: int, progress: TaskProgress) -> None:
            bridge = bridge_ref()
            if bridge is None:
                return
            with lock:
                delivery_id = alloc()
                pending.add(delivery_id)
            try:
                bridge.progress.emit(delivery_id, task_id, kind, context, progress)
            except RuntimeError:
                with lock:
                    pending.discard(delivery_id)

        return _emit

    def cancel_task(self, task_id: int) -> bool:
        """Cooperatively request cancellation of an active cancellable task."""
        with self._accounting_lock:
            event = self._task_cancel_events.get(task_id)
        if event is None or event.is_set():
            return False
        event.set()
        self.task_cancelling.emit(task_id)
        return True

    def load_projects(self) -> None:
        """Asynchronously load the list of version-controlled projects."""
        if self._is_closing or self._is_shutdown:
            return
        self._projects_seq += 1
        seq = self._projects_seq
        self.projects_loading.emit()
        self._submit("list_projects", self._service.list_projects, seq)

    def load_file_types(self, *, force: bool = False) -> None:
        """Asynchronously fetch file type presets via ``list_file_types``."""
        if self._is_closing or self._is_shutdown:
            return
        if not force and self._file_types_cache is not None:
            self.file_types_loaded.emit(self._file_types_cache)
            return
        self._submit("list_file_types", self._service.list_file_types)

    def open_project(self, repo_id: str) -> None:
        """Select a project and asynchronously fetch its metadata and commit history."""
        if self._is_closing or self._is_shutdown:
            return
        self._page_gen += 1
        self._active_repo_id = repo_id
        self._project_seq += 1
        self._snapshot_seq += 1
        self._compare_seq += 1
        self._active_scan_task_id = None
        self._active_commit_task_id = None
        if self._active_compare_task_id is not None:
            self.cancel_task(self._active_compare_task_id)
            self._active_compare_task_id = None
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

    def refresh_active_project(self, repo_id: str) -> None:
        """Read-only refresh of project metadata and history for the active project.

        Invalidates older in-flight reads without changing ``page_generation``
        and never triggers any write operation.
        """
        if self._is_closing or self._is_shutdown:
            return
        if repo_id != self._active_repo_id:
            return
        self._project_seq += 1
        seq = self._project_seq
        self._detail_in_flight.clear()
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
        """Leave the active project page and invalidate in-flight project/scan views."""
        self._page_gen += 1
        self._active_repo_id = None
        self._project_seq += 1
        self._snapshot_seq += 1
        self._compare_seq += 1
        self._active_scan_task_id = None
        self._active_commit_task_id = None
        if self._active_compare_task_id is not None:
            self.cancel_task(self._active_compare_task_id)
            self._active_compare_task_id = None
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

    def load_snapshot_files(self, repo_id: str, commit_id: str) -> int | None:
        """Asynchronously load the full snapshot file list for ``(repo_id, commit_id)``."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id != self._active_repo_id:
            return None

        self._snapshot_seq += 1
        snap_seq = self._snapshot_seq
        self.snapshot_loading.emit(repo_id, commit_id)
        submitted = self._submit(
            "get_snapshot_files",
            lambda rid=repo_id, cid=commit_id: self._service.get_snapshot_files(rid, cid),
            (snap_seq, repo_id, commit_id),
        )
        if submitted is None:
            self.snapshot_failed.emit(repo_id, commit_id, "无法提交快照读取任务。")
            return None
        return submitted

    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str
    ) -> int | None:
        """Asynchronously compare two commits of ``repo_id`` (read-only)."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id != self._active_repo_id:
            return None

        if self._active_compare_task_id is not None:
            self.cancel_task(self._active_compare_task_id)

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        self._compare_seq += 1
        cmp_seq = self._compare_seq
        page_gen = self._page_gen
        context = (task_id, cmp_seq, page_gen, repo_id, base_commit_id, target_commit_id)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("compare_versions", context),
        )
        self._active_compare_task_id = task_id
        self.compare_started.emit(task_id, repo_id)

        submitted = self._submit(
            "compare_versions",
            lambda rid=repo_id, b=base_commit_id, t=target_commit_id, wt=worker_task: (
                self._service.compare_versions(rid, b, t, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            if self._active_compare_task_id == task_id:
                self._active_compare_task_id = None
            self.compare_failed.emit(task_id, repo_id, "REPOSITORY_ERROR", "无法启动版本比较任务。")
            return None
        return task_id

    def export_version(
        self, repo_id: str, commit_id: str, target_dir: Path
    ) -> int | None:
        """Start asynchronous full-version export for ``(repo_id, commit_id)``."""
        if self._is_closing or self._is_shutdown:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        context = (task_id, repo_id, commit_id)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("export_version", context),
        )
        self._active_export_task_id = task_id
        self.export_started.emit(task_id, repo_id, commit_id)

        submitted = self._submit(
            "export_version",
            lambda rid=repo_id, cid=commit_id, dst=target_dir, wt=worker_task: (
                self._service.export_version(rid, cid, dst, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            if self._active_export_task_id == task_id:
                self._active_export_task_id = None
            self.export_failed.emit(
                task_id, repo_id, commit_id, "REPOSITORY_ERROR", "无法启动导出任务。"
            )
            return None
        return task_id

    def preview_rebind(self, repo_id: str, new_root_path: Path) -> int | None:
        """Asynchronously scan candidate directory for rebinding ``repo_id``."""
        if self._is_closing or self._is_shutdown:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        context = (task_id, repo_id)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("preview_rebind", context),
        )
        self._active_rebind_task_id = task_id
        submitted = self._submit(
            "preview_rebind",
            lambda rid=repo_id, rp=new_root_path, wt=worker_task: (
                self._service.preview_rebind(rid, rp, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            if self._active_rebind_task_id == task_id:
                self._active_rebind_task_id = None
            self.rebind_preview_failed.emit(
                task_id, repo_id, "REPOSITORY_ERROR", "无法启动候选目录扫描任务。"
            )
            return None
        return task_id

    def confirm_rebind(self, repo_id: str, preview_token: str) -> int | None:
        """Asynchronously confirm rebinding ``repo_id`` (mutually exclusive per repo)."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id in self._repo_busy_ops:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        page_gen = self._page_gen
        context = (task_id, page_gen, repo_id)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("confirm_rebind", context),
        )
        self._active_rebind_task_id = task_id
        self._mark_repo_busy(repo_id, "rebind")

        submitted = self._submit(
            "confirm_rebind",
            lambda rid=repo_id, tok=preview_token, wt=worker_task: (
                self._service.confirm_rebind(rid, tok, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            if self._active_rebind_task_id == task_id:
                self._active_rebind_task_id = None
            self._clear_repo_busy(repo_id, "rebind")
            self.rebind_confirm_failed.emit(
                task_id, repo_id, "REPOSITORY_ERROR", "无法启动重新绑定确认任务。"
            )
            return None
        return task_id

    def verify_repository(self, repo_id: str) -> int | None:
        """Asynchronously run read-only repository integrity verification."""
        if self._is_closing or self._is_shutdown:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        context = (task_id, repo_id)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("verify_repository", context),
        )
        self._active_verify_task_id = task_id

        submitted = self._submit(
            "verify_repository",
            lambda rid=repo_id, wt=worker_task: self._service.verify_repository(rid, wt),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            if self._active_verify_task_id == task_id:
                self._active_verify_task_id = None
            self.verify_failed.emit(
                task_id, repo_id, "REPOSITORY_ERROR", "无法启动完整性检查任务。"
            )
            return None
        return task_id

    def register_project(
        self,
        name: str,
        root_path: Path,
        file_type_ids: Sequence[str],
    ) -> int | None:
        """Start asynchronous project registration and return its ``task_id``."""
        if self._is_closing or self._is_shutdown:
            return None
        if self._active_register_task_id is not None:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        origin_page_gen = self._page_gen
        context = (task_id, origin_page_gen)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("register_project", context),
        )
        type_ids_tuple = tuple(file_type_ids)
        self._active_register_task_id = task_id
        self.register_started.emit(task_id)

        submitted = self._submit(
            "register_project",
            lambda n=name, rp=root_path, fts=type_ids_tuple, wt=worker_task: (
                self._service.register_project(n, rp, fts, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            self._active_register_task_id = None
            self.register_failed.emit(task_id, "REPOSITORY_ERROR", "无法启动注册任务。")
            return None
        return task_id

    def update_file_types(
        self,
        repo_id: str,
        file_type_ids: Sequence[str],
    ) -> int | None:
        """Asynchronously save tracked file type configuration for ``repo_id``."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id in self._repo_busy_ops:
            return None

        self._mark_repo_busy(repo_id, "config")
        type_ids_tuple = tuple(file_type_ids)
        self.file_types_update_started.emit(repo_id)

        submitted = self._submit(
            "update_file_types",
            lambda rid=repo_id, fts=type_ids_tuple: self._service.update_file_types(rid, fts),
            repo_id,
        )
        if submitted is None:
            self._clear_repo_busy(repo_id, "config")
            self.file_types_update_failed.emit(repo_id, "无法提交文件类型保存任务。")
            return None
        return submitted

    def scan_changes(self, repo_id: str) -> int | None:
        """Start asynchronous workspace scan for ``repo_id`` and return its ``task_id``."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id in self._repo_busy_ops:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        page_gen = self._page_gen
        config_gen = self._config_generations.get(repo_id, 0)
        context = (task_id, page_gen, repo_id, config_gen)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("scan_changes", context),
        )
        self._active_scan_task_id = task_id
        self._mark_repo_busy(repo_id, "scan")
        self.scan_started.emit(task_id, repo_id)

        submitted = self._submit(
            "scan_changes",
            lambda rid=repo_id, wt=worker_task: self._service.scan_changes(rid, wt),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            self._active_scan_task_id = None
            self._clear_repo_busy(repo_id, "scan")
            self.scan_failed.emit(task_id, repo_id, "REPOSITORY_ERROR", "无法启动扫描任务。")
            return None
        return task_id

    def commit_version(
        self, repo_id: str, preview_token: str, message: str
    ) -> int | None:
        """Start asynchronous commit for ``repo_id`` and return its ``task_id``."""
        if self._is_closing or self._is_shutdown:
            return None
        if repo_id in self._repo_busy_ops:
            return None

        with self._accounting_lock:
            task_id = self._alloc_id_locked()
            cancel_event = threading.Event()
            self._task_cancel_events[task_id] = cancel_event

        page_gen = self._page_gen
        config_gen = self._config_generations.get(repo_id, 0)
        context = (task_id, page_gen, repo_id, config_gen)
        worker_task = WorkerTask(
            task_id=task_id,
            cancel_event=cancel_event,
            emit_progress=self._make_progress_emitter("commit_version", context),
        )
        self._active_commit_task_id = task_id
        self._mark_repo_busy(repo_id, "commit")
        self.commit_started.emit(task_id, repo_id)

        submitted = self._submit(
            "commit_version",
            lambda rid=repo_id, tok=preview_token, msg=message, wt=worker_task: (
                self._service.commit(rid, tok, msg, wt)
            ),
            context,
            job_id=task_id,
            worker_task=worker_task,
        )
        if submitted is None:
            with self._accounting_lock:
                self._task_cancel_events.pop(task_id, None)
            self._active_commit_task_id = None
            self._clear_repo_busy(repo_id, "commit")
            self.commit_failed.emit(task_id, repo_id, "REPOSITORY_ERROR", "无法启动提交任务。")
            return None
        return task_id

    # ------------------------------------------------------------ Progress & result handlers

    def _on_job_progress(
        self,
        delivery_id: int,
        task_id: int,
        kind: str,
        context: Any,
        progress: TaskProgress,
    ) -> None:
        try:
            if self._is_closing or self._is_shutdown:
                return

            if kind == "register_project":
                if task_id != self._active_register_task_id:
                    return
                self.register_progress.emit(task_id, progress)
                return

            if kind == "scan_changes":
                ctx_task_id, page_gen, repo_id, config_gen = context
                if (
                    ctx_task_id != self._active_scan_task_id
                    or page_gen != self._page_gen
                    or repo_id != self._active_repo_id
                    or config_gen != self._config_generations.get(repo_id, 0)
                ):
                    return
                self.scan_progress.emit(task_id, progress)
                return

            if kind == "commit_version":
                ctx_task_id, page_gen, repo_id, config_gen = context
                if (
                    ctx_task_id != self._active_commit_task_id
                    or page_gen != self._page_gen
                    or repo_id != self._active_repo_id
                    or config_gen != self._config_generations.get(repo_id, 0)
                ):
                    return
                self.commit_progress.emit(task_id, progress)
                return

            if kind == "export_version":
                ctx_task_id, _repo_id, _commit_id = context
                if ctx_task_id != self._active_export_task_id:
                    return
                self.export_progress.emit(task_id, progress)
                return

            if kind == "preview_rebind":
                ctx_task_id, _repo_id = context
                if ctx_task_id != self._active_rebind_task_id:
                    return
                self.rebind_preview_progress.emit(task_id, progress)
                return

            if kind == "confirm_rebind":
                ctx_task_id, _page_gen, _repo_id = context
                if ctx_task_id != self._active_rebind_task_id:
                    return
                self.rebind_confirm_progress.emit(task_id, progress)
                return

            if kind == "verify_repository":
                ctx_task_id, _repo_id = context
                if ctx_task_id != self._active_verify_task_id:
                    return
                self.verify_progress.emit(task_id, progress)
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._is_shutdown:
                QTimer.singleShot(0, self._poll_shutdown)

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
            if kind == "register_project":
                task_id, origin_page_gen = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_register_task_id == task_id:
                    self._active_register_task_id = None
                if self._is_closing or self._is_shutdown:
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.register_cancelled.emit(task_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.register_failed.emit(task_id, code, format_vc_error(error))
                else:
                    commit: CommitRecord = result
                    origin_still_active = origin_page_gen == self._page_gen
                    self.register_succeeded.emit(task_id, commit, origin_still_active)
                return

            if kind == "scan_changes":
                task_id, page_gen, repo_id, config_gen = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_scan_task_id == task_id:
                    self._active_scan_task_id = None
                self._clear_repo_busy(repo_id, "scan")
                if self._is_closing or self._is_shutdown:
                    return
                if (
                    page_gen != self._page_gen
                    or repo_id != self._active_repo_id
                    or config_gen != self._config_generations.get(repo_id, 0)
                ):
                    self.scan_settled.emit(task_id, repo_id)
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.scan_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.scan_failed.emit(task_id, repo_id, code, format_vc_error(error))
                else:
                    preview: ChangePreview = result
                    self.scan_succeeded.emit(task_id, repo_id, preview)
                return

            if kind == "commit_version":
                task_id, page_gen, repo_id, config_gen = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_commit_task_id == task_id:
                    self._active_commit_task_id = None
                self._clear_repo_busy(repo_id, "commit")
                if self._is_closing or self._is_shutdown:
                    return
                origin_still_active = (
                    page_gen == self._page_gen
                    and repo_id == self._active_repo_id
                    and config_gen == self._config_generations.get(repo_id, 0)
                )
                if error is not None:
                    # Always settle the originating commit dialog (by task_id) so a
                    # switched-away dialog never hangs in "committing"/"cancelling".
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.commit_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.commit_failed.emit(task_id, repo_id, code, format_vc_error(error))
                else:
                    commit: CommitRecord = result
                    # Invalidate any stale cached details/reads for this repository.
                    for key in [k for k in self._detail_cache if k[0] == repo_id]:
                        self._detail_cache.pop(key, None)
                    if self._active_repo_id == repo_id:
                        self._project_seq += 1
                    self.commit_succeeded.emit(task_id, repo_id, commit, origin_still_active)
                return

            if kind == "update_file_types":
                repo_id = context
                self._clear_repo_busy(repo_id, "config")
                if self._is_closing or self._is_shutdown:
                    return
                if error is not None:
                    self.file_types_update_failed.emit(repo_id, format_vc_error(error))
                else:
                    new_gen = self._config_generations.get(repo_id, 0) + 1
                    self._config_generations[repo_id] = new_gen
                    if self._active_repo_id == repo_id:
                        self._active_scan_task_id = None
                    updated_project: ProjectRecord = result
                    self.file_types_updated.emit(repo_id, updated_project, new_gen)
                return

            if self._is_closing or self._is_shutdown:
                return

            if kind == "list_file_types":
                if error is not None:
                    self.file_types_failed.emit(format_vc_error(error))
                else:
                    presets: tuple[FileType, ...] = tuple(result)
                    self._file_types_cache = presets
                    self.file_types_loaded.emit(presets)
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
                return

            if kind == "get_snapshot_files":
                snap_seq, repo_id, commit_id = context
                if snap_seq != self._snapshot_seq or repo_id != self._active_repo_id:
                    return
                if error is not None:
                    self.snapshot_failed.emit(repo_id, commit_id, format_vc_error(error))
                else:
                    files: tuple[SnapshotFile, ...] = tuple(result)
                    self.snapshot_loaded.emit(repo_id, commit_id, files)
                return

            if kind == "compare_versions":
                task_id, cmp_seq, page_gen, repo_id, base_id, target_id = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_compare_task_id == task_id:
                    self._active_compare_task_id = None
                if (
                    self._is_closing
                    or self._is_shutdown
                    or cmp_seq != self._compare_seq
                    or page_gen != self._page_gen
                    or repo_id != self._active_repo_id
                ):
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.compare_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.compare_failed.emit(task_id, repo_id, code, format_vc_error(error))
                else:
                    self.compare_succeeded.emit(
                        task_id, repo_id, base_id, target_id, tuple(result)
                    )
                return

            if kind == "export_version":
                task_id, repo_id, commit_id = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_export_task_id == task_id:
                    self._active_export_task_id = None
                if self._is_closing or self._is_shutdown:
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.export_cancelled.emit(task_id, repo_id, commit_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.export_failed.emit(
                            task_id, repo_id, commit_id, code, format_vc_error(error)
                        )
                else:
                    export_res: ExportResult = result
                    self.export_succeeded.emit(task_id, repo_id, commit_id, export_res)
                return

            if kind == "preview_rebind":
                task_id, repo_id = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_rebind_task_id == task_id:
                    self._active_rebind_task_id = None
                if self._is_closing or self._is_shutdown:
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.rebind_preview_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.rebind_preview_failed.emit(
                            task_id, repo_id, code, format_vc_error(error)
                        )
                else:
                    rebind_preview: ChangePreview = result
                    self.rebind_preview_succeeded.emit(task_id, repo_id, rebind_preview)
                return

            if kind == "confirm_rebind":
                task_id, page_gen, repo_id = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_rebind_task_id == task_id:
                    self._active_rebind_task_id = None
                self._clear_repo_busy(repo_id, "rebind")
                if self._is_closing or self._is_shutdown:
                    return
                origin_still_active = (
                    page_gen == self._page_gen and repo_id == self._active_repo_id
                )
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.rebind_confirm_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.rebind_confirm_failed.emit(
                            task_id, repo_id, code, format_vc_error(error)
                        )
                else:
                    updated_proj: ProjectRecord = result
                    self._config_generations[repo_id] = (
                        self._config_generations.get(repo_id, 0) + 1
                    )
                    self.rebind_confirm_succeeded.emit(
                        task_id, repo_id, updated_proj, origin_still_active
                    )
                return

            if kind == "verify_repository":
                task_id, repo_id = context
                with self._accounting_lock:
                    self._task_cancel_events.pop(task_id, None)
                if self._active_verify_task_id == task_id:
                    self._active_verify_task_id = None
                if self._is_closing or self._is_shutdown:
                    return
                if error is not None:
                    if isinstance(error, VersionControlError) and error.code == "CANCELLED":
                        self.verify_cancelled.emit(task_id, repo_id)
                    else:
                        code = (
                            error.code
                            if isinstance(error, VersionControlError)
                            else "REPOSITORY_ERROR"
                        )
                        self.verify_failed.emit(task_id, repo_id, code, format_vc_error(error))
                else:
                    report: VerifyReport = result
                    self.verify_succeeded.emit(task_id, repo_id, report)
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._is_shutdown:
                QTimer.singleShot(0, self._poll_shutdown)

    # ------------------------------------------------------------ Shutdown drain

    def begin_shutdown(self) -> None:
        """Start non-blocking drain of all P6 workers, cancel active tasks, and settle."""
        if self._is_shutdown or self._is_closing:
            return
        self._is_closing = True
        self._page_gen += 1
        self._projects_seq += 1
        self._project_seq += 1
        self._active_repo_id = None
        self._active_scan_task_id = None
        self._active_commit_task_id = None
        self._active_compare_task_id = None
        self._active_export_task_id = None
        self._active_rebind_task_id = None
        self._active_verify_task_id = None
        self._active_register_task_id = None
        self._snapshot_seq += 1
        self._compare_seq += 1
        self._detail_in_flight.clear()
        self._repo_busy_ops.clear()

        with self._accounting_lock:
            for event in self._task_cancel_events.values():
                event.set()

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
        for sig, slot in (
            (self._bridge.completed, self._on_job_completed),
            (self._bridge.progress, self._on_job_progress),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        with self._accounting_lock:
            self._task_cancel_events.clear()
        self._detail_cache.clear()
        self._is_shutdown = True
        if not self._shutdown_emitted:
            self._shutdown_emitted = True
            self.shutdown_finished.emit()
