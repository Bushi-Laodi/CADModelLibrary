from __future__ import annotations

import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.contracts import Category, ModelMetadata, ModelRecord, SearchQuery
from cad_library.core.cad import CadLoader
from cad_library.core.rendering import ThumbnailRenderer
from cad_library.exceptions import ModelNotFoundError
from cad_library.ui import ThumbnailWorkflow
from cad_library.ui.widgets import ModelPreviewWidget

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    assert isinstance(app, QApplication)
    return app


def _pump_until(predicate: Any, timeout_ms: int = 10000) -> int:
    """Run a Qt event loop with a heartbeat timer until predicate() is True."""
    ticks = 0
    loop = QEventLoop()

    heartbeat = QTimer()
    heartbeat.setInterval(10)

    def _on_tick() -> None:
        nonlocal ticks
        ticks += 1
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
        raise TimeoutError(f"Condition not met within {timeout_ms}ms (ticks={ticks}).")
    return ticks


class _SimpleFakeService:
    """Minimal thread-safe fake ModelServicePort for shutdown tests."""

    def __init__(self, store_dir: Path, block_set_event: threading.Event | None = None) -> None:
        self._thumbs = store_dir / "thumbnails"
        self._thumbs.mkdir(parents=True, exist_ok=True)
        self._paths: dict[int, Path] = {1: FIXTURE_STEP, 2: FIXTURE_STL}
        self._block_set_event = block_set_event
        self.set_started = threading.Event()
        self.registered_count = 0

    def resolve_model_path(self, model_id: int) -> Path:
        if model_id not in self._paths:
            raise ModelNotFoundError(f"Model {model_id} missing.")
        return self._paths[model_id]

    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord:
        self.set_started.set()
        if self._block_set_event is not None:
            self._block_set_event.wait(timeout=5.0)
        dest = self._thumbs / f"m_{model_id}.png"
        shutil.copy2(png_path, dest)
        self.registered_count += 1
        return ModelRecord(
            id=model_id,
            name=f"M{model_id}",
            format="step",
            file_path="models/1.step",
            thumbnail_path=f"thumbnails/{dest.name}",
            description="",
            category_id=None,
            tags=(),
            sha256="0" * 64,
            size_bytes=10,
            created_at="2026-12-01T00:00:00.000000Z",
            updated_at="2026-12-01T00:00:00.000000Z",
        )

    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord:
        raise NotImplementedError

    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]:
        return []

    def get_model(self, model_id: int) -> ModelRecord:
        raise NotImplementedError

    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord:
        raise NotImplementedError

    def delete_model(self, model_id: int) -> None:
        raise NotImplementedError

    def resolve_thumbnail_path(self, model_id: int) -> Path | None:
        return None

    def export_model(self, model_id: int, destination: Path) -> Path:
        raise NotImplementedError

    def list_categories(self) -> list[Category]:
        return []

    def create_category(self, name: str) -> Category:
        raise NotImplementedError

    def list_tags(self) -> list[str]:
        return []


def test_preview_begin_shutdown_when_idle_is_queued_and_once(qapp: QApplication) -> None:
    widget = ModelPreviewWidget(CadLoader())
    done_count = 0

    def _on_done() -> None:
        nonlocal done_count
        done_count += 1

    widget.shutdown_finished.connect(_on_done)
    widget.begin_shutdown()
    # Queued emission: must not fire synchronously before returning.
    assert done_count == 0
    # Calling begin_shutdown() repeatedly must still emit only once.
    widget.begin_shutdown()

    _pump_until(lambda: done_count == 1)
    assert widget.state == "shutdown"
    widget.begin_shutdown()
    qapp.processEvents()
    assert done_count == 1


def test_preview_begin_shutdown_drains_late_vtk_mesh_non_blocking(
    qapp: QApplication,
) -> None:
    real_loader = CadLoader()
    started = threading.Event()
    release = threading.Event()

    class _SlowLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            started.set()
            release.wait(timeout=5.0)
            return real_loader.load_polydata(source)

    widget = ModelPreviewWidget(_SlowLoader())
    widget.resize(240, 240)
    widget.show()
    qapp.processEvents()

    done_count = 0

    def _on_done() -> None:
        nonlocal done_count
        done_count += 1

    widget.shutdown_finished.connect(_on_done)
    widget.load_model(FIXTURE_STEP)
    assert started.wait(timeout=3.0)

    widget.begin_shutdown()
    assert widget.state == "closing"
    assert done_count == 0

    # Release worker after a short delay while Qt heartbeat continues ticking.
    QTimer.singleShot(80, release.set)
    ticks = _pump_until(lambda: done_count == 1)
    assert ticks >= 2
    assert widget.state == "shutdown"
    assert widget.has_model() is False

    # Calling begin_shutdown again does not re-emit.
    widget.begin_shutdown()
    qapp.processEvents()
    assert done_count == 1


def test_workflow_begin_shutdown_when_idle_and_busy_cleans_temp_png(
    qapp: QApplication, tmp_path: Path
) -> None:
    # 1. Idle workflow
    staging_idle = tmp_path / "staging_idle"
    svc_idle = _SimpleFakeService(tmp_path / "store_idle")
    loader = CadLoader()
    wf_idle = ThumbnailWorkflow(svc_idle, ThumbnailRenderer(loader), loader, staging_idle)
    idle_done = 0

    def _on_idle_done() -> None:
        nonlocal idle_done
        idle_done += 1

    wf_idle.shutdown_finished.connect(_on_idle_done)
    wf_idle.begin_shutdown()
    assert idle_done == 0
    wf_idle.begin_shutdown()
    _pump_until(lambda: idle_done == 1)
    assert wf_idle.is_shutdown is True
    assert idle_done == 1

    # 2. Busy workflow blocked inside set_thumbnail (temp PNG owned by register task)
    staging_busy = tmp_path / "staging_busy"
    release_set = threading.Event()
    svc_busy = _SimpleFakeService(tmp_path / "store_busy", block_set_event=release_set)
    wf_busy = ThumbnailWorkflow(svc_busy, ThumbnailRenderer(loader), loader, staging_busy)
    busy_done = 0

    def _on_busy_done() -> None:
        nonlocal busy_done
        busy_done += 1

    wf_busy.shutdown_finished.connect(_on_busy_done)
    wf_busy.request(1)

    _pump_until(lambda: svc_busy.set_started.is_set())
    session_dir = wf_busy.session_dir
    assert session_dir.exists()

    wf_busy.begin_shutdown()
    assert busy_done == 0

    QTimer.singleShot(80, release_set.set)
    ticks = _pump_until(lambda: busy_done == 1)
    assert ticks >= 2
    assert wf_busy.is_shutdown is True
    # Session dir and temp PNG must be completely cleaned before shutdown_finished.
    assert not session_dir.exists()
    assert busy_done == 1


def test_workflow_begin_shutdown_drops_late_polydata_without_rendering(
    qapp: QApplication, tmp_path: Path
) -> None:
    real_loader = CadLoader()
    load_started = threading.Event()
    release_load = threading.Event()
    render_calls = 0

    class _BlockingLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            load_started.set()
            release_load.wait(timeout=5.0)
            return real_loader.load_polydata(source)

    class _CountingRenderer(ThumbnailRenderer):
        def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path:
            nonlocal render_calls
            render_calls += 1
            return super().render_polydata(polydata, output)

    loader = _BlockingLoader()
    svc = _SimpleFakeService(tmp_path / "store_late")
    wf = ThumbnailWorkflow(svc, _CountingRenderer(loader), loader, tmp_path / "staging_late")
    done = 0

    def _on_done() -> None:
        nonlocal done
        done += 1

    wf.shutdown_finished.connect(_on_done)
    wf.request(1)
    assert load_started.wait(timeout=3.0)

    wf.begin_shutdown()
    QTimer.singleShot(50, release_load.set)
    _pump_until(lambda: done == 1)

    assert render_calls == 0
    assert svc.registered_count == 0
    assert not wf.session_dir.exists()
    time.sleep(0.02)
    qapp.processEvents()
    assert done == 1
