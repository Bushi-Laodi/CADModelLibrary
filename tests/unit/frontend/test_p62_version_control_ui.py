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
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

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
