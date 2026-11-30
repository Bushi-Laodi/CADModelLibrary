from __future__ import annotations

import shutil
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.contracts import Category, ModelMetadata, ModelRecord, SearchQuery
from cad_library.core.cad import CadLoader
from cad_library.core.rendering import ThumbnailRenderError, ThumbnailRenderer
from cad_library.exceptions import ModelNotFoundError, StorageError
from cad_library.ui import ThumbnailWorkflow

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


class _FakeModelService:
    """In-memory ModelServicePort fake for frontend workflow tests (no SQLite)."""

    def __init__(self, store_dir: Path) -> None:
        self._store_dir = store_dir
        self._thumbs_dir = store_dir / "thumbnails"
        self._thumbs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._paths: dict[int, Path] = {}
        self._registered_thumbs: dict[int, list[Path]] = {}
        self.deleted_ids: list[int] = []
        self.fail_set_thumbnail_ids: set[int] = set()
        self.resolve_threads: list[int] = []
        self.set_thumbnail_threads: list[int] = []

    def add_model(self, model_id: int, path: Path) -> None:
        with self._lock:
            self._paths[model_id] = path

    def get_registered_thumbnails(self, model_id: int) -> list[Path]:
        with self._lock:
            return list(self._registered_thumbs.get(model_id, []))

    def resolve_model_path(self, model_id: int) -> Path:
        with self._lock:
            self.resolve_threads.append(threading.get_ident())
            if model_id not in self._paths:
                raise ModelNotFoundError(f"Model {model_id} does not exist.")
            return self._paths[model_id]

    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord:
        with self._lock:
            self.set_thumbnail_threads.append(threading.get_ident())
            if model_id not in self._paths:
                raise ModelNotFoundError(f"Model {model_id} does not exist.")
            if model_id in self.fail_set_thumbnail_ids:
                raise StorageError(f"Simulated thumbnail storage failure for {model_id}.")
            dest = self._thumbs_dir / f"model_{model_id}_{len(self._registered_thumbs.get(model_id, []))}.png"
            shutil.copy2(png_path, dest)
            self._registered_thumbs.setdefault(model_id, []).append(dest)
            return ModelRecord(
                id=model_id,
                name=f"Model {model_id}",
                format="step",
                file_path=f"models/{model_id}.step",
                thumbnail_path=f"thumbnails/{dest.name}",
                description="",
                category_id=None,
                tags=(),
                sha256="0" * 64,
                size_bytes=1,
                created_at="2026-11-30T00:00:00.000000Z",
                updated_at="2026-11-30T00:00:00.000000Z",
            )

    def delete_model(self, model_id: int) -> None:
        with self._lock:
            self.deleted_ids.append(model_id)

    # Unused ModelServicePort methods kept minimal for structural completeness.
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord:
        raise NotImplementedError

    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]:
        return []

    def get_model(self, model_id: int) -> ModelRecord:
        raise NotImplementedError

    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord:
        raise NotImplementedError

    def resolve_thumbnail_path(self, model_id: int) -> Path | None:
        thumbs = self.get_registered_thumbnails(model_id)
        return thumbs[-1] if thumbs else None

    def export_model(self, model_id: int, destination: Path) -> Path:
        raise NotImplementedError

    def list_categories(self) -> list[Category]:
        return []

    def create_category(self, name: str) -> Category:
        raise NotImplementedError

    def list_tags(self) -> list[str]:
        return []


def _wait_for_count(
    signals: list[Any],
    expected_count: int,
    trigger: Any,
    timeout_ms: int = 15000,
) -> list[tuple[str, tuple[Any, ...]]]:
    events: list[tuple[str, tuple[Any, ...]]] = []
    loop = QEventLoop()

    def _make_slot(tag: str) -> Any:
        def _slot(*args: Any) -> None:
            events.append((tag, args))
            if len(events) >= expected_count:
                loop.quit()
        return _slot

    slots = []
    for tag, sig in signals:
        slot = _make_slot(tag)
        sig.connect(slot)
        slots.append((sig, slot))

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    try:
        timer.start(timeout_ms)
        trigger()
        if len(events) < expected_count:
            loop.exec()
    finally:
        timer.stop()
        for sig, slot in slots:
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    if len(events) < expected_count:
        raise TimeoutError(
            f"Expected {expected_count} events within {timeout_ms}ms, got {events}."
        )
    return events


def test_step_and_stl_thumbnail_generation_and_registration(
    qapp: QApplication, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    service.add_model(1, FIXTURE_STEP)
    service.add_model(2, FIXTURE_STL)

    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    try:
        events = _wait_for_count(
            [("finished", workflow.finished), ("failed", workflow.failed)],
            expected_count=2,
            trigger=lambda: (workflow.request(1), workflow.request(2)),
        )
        assert {tag for tag, _ in events} == {"finished"}
        assert {args[0] for _, args in events} == {1, 2}

        for mid in (1, 2):
            thumbs = service.get_registered_thumbnails(mid)
            assert len(thumbs) == 1
            with Image.open(thumbs[0]) as img:
                assert img.format == "PNG"
                assert img.size == (256, 256)
                assert img.mode == "RGB"

        # Temporary PNGs must be cleaned up after registration.
        assert list(workflow.session_dir.glob("*.png")) == []
        assert service.deleted_ids == []
    finally:
        workflow.shutdown()


def test_error_handling_model_missing_file_missing_and_parse_error(
    qapp: QApplication, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    missing_file = tmp_path / "no_such_part.step"
    corrupt_file = tmp_path / "corrupt_part.step"
    corrupt_file.write_text("not valid step content")

    service.add_model(10, missing_file)
    service.add_model(11, corrupt_file)

    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    try:
        events = _wait_for_count(
            [("finished", workflow.finished), ("failed", workflow.failed)],
            expected_count=3,
            trigger=lambda: (
                workflow.request(999),  # model_id does not exist
                workflow.request(10),   # CAD file does not exist
                workflow.request(11),   # CAD file corrupt
            ),
        )
        assert all(tag == "failed" for tag, _ in events)
        by_id = {args[0]: args[1] for _, args in events}
        assert set(by_id.keys()) == {999, 10, 11}
        assert "no_such_part.step" in by_id[10]
        assert "corrupt_part.step" in by_id[11]
        assert str(tmp_path) not in by_id[10]
        assert str(tmp_path) not in by_id[11]

        # Original CAD file never deleted and delete_model never called.
        assert corrupt_file.exists()
        assert service.deleted_ids == []
        assert list(workflow.session_dir.glob("*.png")) == [] if workflow.session_dir.exists() else True
    finally:
        workflow.shutdown()


def test_png_render_failure_and_registration_failure_cleanup(
    qapp: QApplication, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    service.add_model(1, FIXTURE_STL)
    service.add_model(2, FIXTURE_STEP)
    service.fail_set_thumbnail_ids.add(2)

    loader = CadLoader()

    class _SelectiveFailRenderer(ThumbnailRenderer):
        def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path:
            if polydata.GetNumberOfPolys() == 1520:
                raise ThumbnailRenderError("Simulated offscreen failure")
            return super().render_polydata(polydata, output)

    renderer = _SelectiveFailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    try:
        events = _wait_for_count(
            [("finished", workflow.finished), ("failed", workflow.failed)],
            expected_count=2,
            trigger=lambda: (workflow.request(1), workflow.request(2)),
        )
        assert all(tag == "failed" for tag, _ in events)
        assert {args[0] for _, args in events} == {1, 2}
        assert service.get_registered_thumbnails(1) == []
        assert service.get_registered_thumbnails(2) == []
        assert service.deleted_ids == []
        assert list(workflow.session_dir.glob("*.png")) == []
    finally:
        workflow.shutdown()


def test_duplicate_request_dedup_and_force_rerun(
    qapp: QApplication, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    service.add_model(1, FIXTURE_STL)

    real_loader = CadLoader()
    started = threading.Event()
    release = threading.Event()
    load_count = 0

    class _SlowLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            nonlocal load_count
            load_count += 1
            if load_count == 1:
                started.set()
                release.wait(timeout=5.0)
            return real_loader.load_polydata(source)

    loader = _SlowLoader()
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    try:
        def _trigger_dedup() -> None:
            workflow.request(1)
            assert started.wait(timeout=3.0)
            # Duplicate without force must be merged.
            workflow.request(1)
            # Duplicate with force=True must trigger exactly one rerun after first completes.
            workflow.request(1, force=True)
            release.set()

        events = _wait_for_count(
            [("finished", workflow.finished), ("failed", workflow.failed)],
            expected_count=2,
            trigger=_trigger_dedup,
        )
        assert events == [("finished", (1,)), ("finished", (1,))]
        assert load_count == 2
        assert len(service.get_registered_thumbnails(1)) == 2
    finally:
        release.set()
        workflow.shutdown()


def test_cancel_in_flight_request(qapp: QApplication, tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    service.add_model(1, FIXTURE_STEP)

    real_loader = CadLoader()
    started = threading.Event()
    release = threading.Event()

    class _BlockingLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            started.set()
            release.wait(timeout=5.0)
            return real_loader.load_polydata(source)

    loader = _BlockingLoader()
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    try:
        assert workflow.cancel(1) is False

        def _trigger_cancel() -> None:
            workflow.request(1)
            assert started.wait(timeout=3.0)
            assert workflow.cancel(1) is True
            release.set()

        events = _wait_for_count(
            [
                ("finished", workflow.finished),
                ("failed", workflow.failed),
                ("cancelled", workflow.cancelled),
            ],
            expected_count=1,
            trigger=_trigger_cancel,
        )
        assert events == [("cancelled", (1,))]
        assert service.get_registered_thumbnails(1) == []
        assert not workflow.is_in_flight(1)
    finally:
        release.set()
        workflow.shutdown()


def test_thread_affinity_worker_vs_gui_and_fallback_mode(
    qapp: QApplication, tmp_path: Path
) -> None:
    gui_tid = threading.get_ident()
    staging = tmp_path / "staging"
    service = _FakeModelService(tmp_path / "store")
    service.add_model(1, FIXTURE_STL)

    load_tids: list[int] = []
    render_tids: list[int] = []
    signal_tids: list[int] = []

    real_loader = CadLoader()

    class _TrackingLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            load_tids.append(threading.get_ident())
            return real_loader.load_polydata(source)

    class _TrackingRenderer(ThumbnailRenderer):
        def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path:
            render_tids.append(threading.get_ident())
            return super().render_polydata(polydata, output)

    loader = _TrackingLoader()
    renderer = _TrackingRenderer(loader)

    # Mode 1: service_thread_safe=True (5-step flow)
    wf_async = ThumbnailWorkflow(
        service, renderer, loader, staging, service_thread_safe=True
    )
    wf_async.finished.connect(lambda _mid: signal_tids.append(threading.get_ident()))
    try:
        _wait_for_count(
            [("finished", wf_async.finished), ("failed", wf_async.failed)],
            expected_count=1,
            trigger=lambda: wf_async.request(1),
        )
        assert load_tids[-1] != gui_tid
        assert service.resolve_threads[-1] != gui_tid
        assert service.set_thumbnail_threads[-1] != gui_tid
        assert render_tids[-1] == gui_tid
        assert signal_tids[-1] == gui_tid
    finally:
        wf_async.shutdown()

    # Mode 2: service_thread_safe=False (fallback keeps Service on GUI thread, CAD load on worker)
    wf_fallback = ThumbnailWorkflow(
        service, renderer, loader, staging, service_thread_safe=False
    )
    try:
        _wait_for_count(
            [("finished", wf_fallback.finished), ("failed", wf_fallback.failed)],
            expected_count=1,
            trigger=lambda: wf_fallback.request(1),
        )
        assert load_tids[-1] != gui_tid
        assert service.resolve_threads[-1] == gui_tid
        assert service.set_thumbnail_threads[-1] == gui_tid
        assert render_tids[-1] == gui_tid
    finally:
        wf_fallback.shutdown()


def test_consecutive_multiple_models_and_temp_dir_cleanup(
    qapp: QApplication, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    stale_dir = staging / "thumbnails-tmp" / "stale_prev_session"
    stale_dir.mkdir(parents=True)
    (stale_dir / "orphan.png").write_bytes(b"stale")

    service = _FakeModelService(tmp_path / "store")
    for mid in (1, 2, 3, 4):
        service.add_model(mid, FIXTURE_STEP if mid % 2 == 1 else FIXTURE_STL)

    loader = CadLoader()
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, staging)

    # Startup stale cleanup removes previous session dir.
    removed = workflow.cleanup_stale_temp_dirs()
    assert removed == 1
    assert not stale_dir.exists()

    events = _wait_for_count(
        [("finished", workflow.finished), ("failed", workflow.failed)],
        expected_count=4,
        trigger=lambda: [workflow.request(mid) for mid in (1, 2, 3, 4)],
    )
    assert all(tag == "finished" for tag, _ in events)
    assert {args[0] for _, args in events} == {1, 2, 3, 4}

    session_dir = workflow.session_dir
    workflow.shutdown()
    assert workflow.is_shutdown is True
    assert not session_dir.exists()
