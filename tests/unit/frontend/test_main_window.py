from __future__ import annotations

import hashlib
import shutil
import sys
import threading
import time
from inspect import signature
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

from cad_library.contracts import Category, ModelMetadata, ModelRecord, SearchQuery
from cad_library.core.cad import CadLoader
from cad_library.core.rendering import ThumbnailRenderer
from cad_library.exceptions import (
    DuplicateModelError,
    ModelNotFoundError,
    StorageError,
    ValidationError,
)
from cad_library.ui import MainWindow, ThumbnailWorkflow
from cad_library.ui.dialogs import BatchCandidate, scan_model_folder
from cad_library.ui.widgets import ModelPreviewWidget

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FIXTURE_STEP = FIXTURES / "block.step"
FIXTURE_STL = FIXTURES / "test_sphere.stl"


def _write_ascii_stl(path: Path, offset: float) -> Path:
    path.write_text(
        "solid triangle\n"
        "facet normal 0 0 1\n"
        "outer loop\n"
        f"vertex {offset} 0 0\n"
        f"vertex {offset + 1} 0 0\n"
        f"vertex {offset} 1 0\n"
        "endloop\n"
        "endfacet\n"
        "endsolid triangle\n",
        encoding="ascii",
    )
    return path


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    assert isinstance(app, QApplication)
    return app


def _pump_until(predicate: Any, timeout_ms: int = 20000) -> int:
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


class _MockModelService:
    """Thread-safe in-memory ModelServicePort implementation for UI unit tests."""

    def __init__(self, root: Path, cad_loader: CadLoader) -> None:
        self._root = root
        self._models_dir = root / "models"
        self._thumbs_dir = root / "thumbnails"
        self._models_dir.mkdir(parents=True, exist_ok=True)
        self._thumbs_dir.mkdir(parents=True, exist_ok=True)
        self._loader = cad_loader
        self._lock = threading.Lock()
        self._next_model_id = 1
        self._next_cat_id = 1
        self._records: dict[int, ModelRecord] = {}
        self._categories: dict[int, Category] = {}
        self._by_sha: dict[str, int] = {}

        # Optional hooks for concurrency / slow-worker tests
        self.slow_resolve_ids: dict[int, tuple[threading.Event, threading.Event]] = {}
        self.slow_list_gate: tuple[threading.Event, threading.Event] | None = None
        self.slow_import_gate: tuple[threading.Event, threading.Event] | None = None

    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord:
        if self.slow_import_gate is not None:
            started, release = self.slow_import_gate
            started.set()
            release.wait(timeout=5.0)
        name = metadata.name.strip()
        if not name:
            raise ValidationError("Model name cannot be empty.")
        self._loader.validate(source)
        raw = source.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        suffix = source.suffix.lower()
        fmt = "step" if suffix in (".step", ".stp") else "stl"

        with self._lock:
            if sha in self._by_sha:
                raise DuplicateModelError(existing_id=self._by_sha[sha])
            mid = self._next_model_id
            self._next_model_id += 1
            rel = f"models/{mid}{suffix}"
            dest = self._root / rel
            shutil.copy2(source, dest)
            ts = f"2026-12-01T00:00:{mid:02d}.000000Z"
            rec = ModelRecord(
                id=mid,
                name=name,
                format=fmt,  # type: ignore[arg-type]
                file_path=rel,
                thumbnail_path=None,
                description=metadata.description,
                category_id=metadata.category_id,
                tags=tuple(sorted(set(metadata.tags))),
                sha256=sha,
                size_bytes=len(raw),
                created_at=ts,
                updated_at=ts,
            )
            self._records[mid] = rec
            self._by_sha[sha] = mid
            return rec

    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]:
        if self.slow_list_gate is not None:
            started, release = self.slow_list_gate
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            items = list(self._records.values())
        kw = query.keyword.casefold().strip()
        res: list[ModelRecord] = []
        for rec in items:
            if kw and kw not in rec.name.casefold() and kw not in rec.description.casefold():
                continue
            if query.category_id is not None and rec.category_id != query.category_id:
                continue
            if query.format is not None and rec.format != query.format:
                continue
            if query.tags and not set(query.tags).issubset(set(rec.tags)):
                continue
            res.append(rec)
        res.sort(key=lambda r: (r.updated_at, r.id), reverse=True)
        return res

    def get_model(self, model_id: int) -> ModelRecord:
        with self._lock:
            rec = self._records.get(model_id)
            if rec is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            return rec

    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord:
        name = metadata.name.strip()
        if not name:
            raise ValidationError("Model name cannot be empty.")
        with self._lock:
            old = self._records.get(model_id)
            if old is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            updated = ModelRecord(
                id=old.id,
                name=name,
                format=old.format,
                file_path=old.file_path,
                thumbnail_path=old.thumbnail_path,
                description=metadata.description,
                category_id=metadata.category_id,
                tags=tuple(sorted(set(metadata.tags))),
                sha256=old.sha256,
                size_bytes=old.size_bytes,
                created_at=old.created_at,
                updated_at="2026-12-01T01:00:00.000000Z",
            )
            self._records[model_id] = updated
            return updated

    def delete_model(self, model_id: int) -> None:
        with self._lock:
            rec = self._records.pop(model_id, None)
            if rec is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            self._by_sha.pop(rec.sha256, None)

    def resolve_model_path(self, model_id: int) -> Path:
        if model_id in self.slow_resolve_ids:
            started, release = self.slow_resolve_ids[model_id]
            started.set()
            release.wait(timeout=5.0)
        with self._lock:
            rec = self._records.get(model_id)
            if rec is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            path = self._root / rec.file_path
            if not path.exists():
                raise StorageError(f"Model file missing: {path.name}")
            return path

    def resolve_thumbnail_path(self, model_id: int) -> Path | None:
        with self._lock:
            rec = self._records.get(model_id)
            if rec is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            if rec.thumbnail_path is None:
                return None
            return self._root / rec.thumbnail_path

    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord:
        with self._lock:
            rec = self._records.get(model_id)
            if rec is None:
                raise ModelNotFoundError(f"Model {model_id} not found.")
            rel = f"thumbnails/model_{model_id}.png"
            dest = self._root / rel
            shutil.copy2(png_path, dest)
            updated = ModelRecord(
                id=rec.id,
                name=rec.name,
                format=rec.format,
                file_path=rec.file_path,
                thumbnail_path=rel,
                description=rec.description,
                category_id=rec.category_id,
                tags=rec.tags,
                sha256=rec.sha256,
                size_bytes=rec.size_bytes,
                created_at=rec.created_at,
                updated_at=rec.updated_at,
            )
            self._records[model_id] = updated
            return updated

    def export_model(self, model_id: int, destination: Path) -> Path:
        if destination.exists():
            raise StorageError(f"Export target already exists: {destination.name}")
        src = self.resolve_model_path(model_id)
        shutil.copy2(src, destination)
        return destination.resolve()

    def list_categories(self) -> list[Category]:
        with self._lock:
            return sorted(self._categories.values(), key=lambda c: c.name)

    def create_category(self, name: str) -> Category:
        clean = name.strip()
        if not clean:
            raise ValidationError("Category name cannot be empty.")
        with self._lock:
            if any(c.name == clean for c in self._categories.values()):
                raise ValidationError(f"Category already exists: {clean}")
            cid = self._next_cat_id
            self._next_cat_id += 1
            cat = Category(id=cid, name=clean)
            self._categories[cid] = cat
            return cat

    def rename_category(self, category_id: int, name: str) -> Category:
        clean = name.strip()
        if not clean or clean in ("全部模型", "未分类"):
            raise ValidationError("Category name is invalid.")
        with self._lock:
            if category_id not in self._categories:
                raise ValidationError("Category not found.")
            if any(c.id != category_id and c.name == clean for c in self._categories.values()):
                raise ValidationError("Category already exists.")
            category = Category(category_id, clean)
            self._categories[category_id] = category
            return category

    def delete_category(self, category_id: int) -> None:
        with self._lock:
            if self._categories.pop(category_id, None) is None:
                raise ValidationError("Category not found.")
            for model_id, record in list(self._records.items()):
                if record.category_id == category_id:
                    self._records[model_id] = ModelRecord(
                        id=record.id,
                        name=record.name,
                        format=record.format,
                        file_path=record.file_path,
                        thumbnail_path=record.thumbnail_path,
                        description=record.description,
                        category_id=None,
                        tags=record.tags,
                        sha256=record.sha256,
                        size_bytes=record.size_bytes,
                        created_at=record.created_at,
                        updated_at=record.updated_at,
                    )

    def list_tags(self) -> list[str]:
        with self._lock:
            tags: set[str] = set()
            for rec in self._records.values():
                tags.update(rec.tags)
            return sorted(tags)


def _make_window(tmp_path: Path) -> tuple[MainWindow, _MockModelService, ModelPreviewWidget, ThumbnailWorkflow]:
    loader = CadLoader()
    service = _MockModelService(tmp_path / "lib", loader)
    preview = ModelPreviewWidget(loader)
    renderer = ThumbnailRenderer(loader)
    workflow = ThumbnailWorkflow(service, renderer, loader, tmp_path / "staging")
    window = MainWindow(service, preview, workflow)
    return window, service, preview, workflow


def test_main_window_frozen_signature() -> None:
    sig = signature(MainWindow.__init__)
    assert list(sig.parameters.keys()) == [
        "self",
        "service",
        "preview",
        "thumbnail_workflow",
        "parent",
    ]
    assert sig.parameters["parent"].default is None


def test_main_window_crud_search_filter_duplicate_and_export(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, service, preview, workflow = _make_window(tmp_path)
    monkeypatch.setattr(
        "cad_library.ui.main_window.QMessageBox.information",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Ok,
    )
    window.show()
    _pump_until(lambda: window._initial_load_started)

    try:
        # 1. Create category
        window.create_category_async("Mechanical")
        _pump_until(lambda: any(c.name == "Mechanical" for c in window.categories))
        cat_id = window.categories[0].id
        window.rename_category_async(cat_id, "Mechanical Parts")
        _pump_until(lambda: window.categories[0].name == "Mechanical Parts")
        assert window.categories[0].id == cat_id

        # 2. Import STEP (categorized) and STL (uncategorized)
        window.import_model_async(
            FIXTURE_STEP,
            ModelMetadata(name="Block Part", description="STEP cube", category_id=cat_id, tags=("steel", "cad")),
        )
        _pump_until(lambda: len(window.model_records) == 1)
        step_id = window.model_records[0].id

        window.import_model_async(
            FIXTURE_STL,
            ModelMetadata(name="Sphere Mesh", description="STL ball", category_id=None, tags=("mesh",)),
        )
        _pump_until(lambda: len(window.model_records) == 2)
        stl_id = next(r.id for r in window.model_records if r.id != step_id)

        # Wait for both thumbnails to register cleanly.
        _pump_until(
            lambda: service.resolve_thumbnail_path(step_id) is not None
            and service.resolve_thumbnail_path(stl_id) is not None
        )
        batch_thumbnail_ids: list[int] = []
        monkeypatch.setattr(workflow, "request", batch_thumbnail_ids.append)

        # 3. Duplicate import shows DuplicateModelError with existing_id
        window.import_model_async(FIXTURE_STEP, ModelMetadata(name="Duplicate Block"))
        _pump_until(lambda: str(step_id) in window.last_error)
        assert len(window.model_records) == 2

        # 4. Search & filter: format=stl
        window.set_search_filters(keyword="", fmt="stl", tags=())
        window.refresh_models()
        _pump_until(lambda: [r.id for r in window.model_records] == [stl_id])

        # Client-side uncategorized filter
        window.set_search_filters(keyword="", fmt=None, tags=())
        window.select_category_filter("uncategorized")
        _pump_until(lambda: [r.id for r in window.model_records] == [stl_id])

        # Category filter
        window.select_category_filter("category", cat_id)
        _pump_until(lambda: [r.id for r in window.model_records] == [step_id])

        # Reset to all
        window.select_category_filter("all")
        _pump_until(lambda: len(window.model_records) == 2)

        # 5. Update metadata
        window.update_model_async(
            step_id,
            ModelMetadata(name="Block Renamed", description="Updated", category_id=cat_id, tags=("steel",)),
        )
        _pump_until(
            lambda: any(r.id == step_id and r.name == "Block Renamed" for r in window.model_records)
        )

        # 6. Export model + refuse overwrite
        export_dest = tmp_path / "exported_block.step"
        window.export_model_async(step_id, export_dest)
        _pump_until(lambda: export_dest.exists())

        window.export_model_async(step_id, export_dest)
        _pump_until(lambda: "already exists" in window.last_error)

        # 7. Select model -> preview loads -> delete selected model -> preview clears
        window.select_model(step_id)
        _pump_until(lambda: preview.has_model() and preview.state == "showing")

        window.delete_model_async(step_id)
        _pump_until(lambda: len(window.model_records) == 1)
        assert preview.has_model() is False
        assert window.selected_model_id is None

        # 8. Batch import: one success, one duplicate, one invalid CAD.
        unique_stl = _write_ascii_stl(tmp_path / "batch_unique.stl", 0.0)
        invalid = tmp_path / "invalid.stl"
        invalid.write_bytes(b"not a valid STL")
        window.start_batch_import(
            (
                BatchCandidate(FIXTURE_STL, "duplicate.stl", "stl"),
                BatchCandidate(unique_stl, "nested/batch_unique.stl", "stl"),
                BatchCandidate(invalid, "invalid.stl", "stl"),
            ),
            cat_id,
        )
        _pump_until(lambda: window._batch_job_id is None)
        _pump_until(lambda: len(service.list_models()) == 2)
        imported = next(record for record in service.list_models() if record.id != stl_id)
        imported_path = service.resolve_model_path(imported.id)
        assert imported.name == "batch_unique"
        assert imported.category_id == cat_id
        assert imported.id in batch_thumbnail_ids

        # 9. Delete category: records and managed files remain, association becomes None.
        window.delete_category_async(cat_id)
        _pump_until(lambda: not window.categories)
        assert service.get_model(imported.id).category_id is None
        assert imported_path.exists()
        assert window._category_filter == ("uncategorized", None)

        # 10. Cancellation settles the current file and does not start the next.
        cancel_first = _write_ascii_stl(tmp_path / "cancel_first.stl", 2.0)
        cancel_second = _write_ascii_stl(tmp_path / "cancel_second.stl", 4.0)
        started = threading.Event()
        release = threading.Event()
        service.slow_import_gate = (started, release)
        window.start_batch_import(
            (
                BatchCandidate(cancel_first, "cancel_first.stl", "stl"),
                BatchCandidate(cancel_second, "cancel_second.stl", "stl"),
            ),
            None,
        )
        assert started.wait(timeout=3.0)
        assert window._batch_cancel is not None
        window._batch_cancel.set()
        release.set()
        _pump_until(lambda: window._batch_job_id is None)
        service.slow_import_gate = None
        assert any(record.name == "cancel_first" for record in service.list_models())
        assert not any(record.name == "cancel_second" for record in service.list_models())
    finally:
        done = 0

        def _on_done() -> None:
            nonlocal done
            done += 1

        window.shutdown_finished.connect(_on_done)
        window.close()
        _pump_until(lambda: done == 1)
        assert window.is_shutdown is True
        assert preview.state == "shutdown"
        assert workflow.is_shutdown is True


def test_main_window_rapid_selection_discards_stale_path(
    qapp: QApplication, tmp_path: Path
) -> None:
    window, service, preview, _workflow = _make_window(tmp_path)
    step_rec = service.import_model(FIXTURE_STEP, ModelMetadata(name="Step"))
    stl_rec = service.import_model(FIXTURE_STL, ModelMetadata(name="Stl"))

    started = threading.Event()
    release = threading.Event()
    service.slow_resolve_ids[step_rec.id] = (started, release)

    window.show()
    _pump_until(lambda: len(window.model_records) == 2)

    try:
        # Select slow STEP first, then immediately switch to fast STL.
        window.select_model(step_rec.id)
        assert started.wait(timeout=3.0)

        window.select_model(stl_rec.id)
        _pump_until(
            lambda: preview.current_source is not None
            and preview.current_source.suffix.lower() == ".stl"
        )

        # Release stale STEP resolve and verify preview stays on STL.
        release.set()
        time.sleep(0.08)
        qapp.processEvents()
        assert window.selected_model_id == stl_rec.id
        assert preview.current_source is not None
        assert preview.current_source.suffix.lower() == ".stl"
    finally:
        release.set()
        done = 0

        def _on_done() -> None:
            nonlocal done
            done += 1

        window.shutdown_finished.connect(_on_done)
        window.close()
        _pump_until(lambda: done == 1)


def test_main_window_busy_close_non_blocking_and_repeated_close_safe(
    qapp: QApplication, tmp_path: Path
) -> None:
    window, service, preview, workflow = _make_window(tmp_path)
    rec = service.import_model(FIXTURE_STEP, ModelMetadata(name="BusyModel"))

    list_started = threading.Event()
    list_release = threading.Event()
    service.slow_list_gate = (list_started, list_release)

    window.show()
    _pump_until(list_started.is_set)

    # Also start a thumbnail request so all 3 layers are busy during close.
    workflow.request(rec.id)

    done_count = 0

    def _on_done() -> None:
        nonlocal done_count
        done_count += 1

    window.shutdown_finished.connect(_on_done)

    # Trigger close multiple times while workers are still running.
    window.close()
    window.close()
    window.begin_shutdown()
    assert window.is_closing is True
    assert done_count == 0

    # Release blocked service worker after 80ms; Qt heartbeat must keep ticking!
    QTimer.singleShot(80, list_release.set)
    ticks = _pump_until(lambda: done_count == 1)
    assert ticks >= 2
    assert done_count == 1
    assert window.is_shutdown is True
    assert preview.state == "shutdown"
    assert workflow.is_shutdown is True
    assert not workflow.session_dir.exists()

    # After shutdown, late UI actions must be no-ops and not crash.
    window.refresh_models()
    window.select_model(rec.id)
    window.close()
    qapp.processEvents()
    assert done_count == 1


def test_batch_folder_scan_filters_and_stable_relative_order(tmp_path: Path) -> None:
    root = tmp_path / "source"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "z.STEP").write_bytes(b"step")
    (root / "ignore.txt").write_text("ignore", encoding="utf-8")
    (nested / "a.stl").write_bytes(b"stl")
    (nested / "b.stp").write_bytes(b"stp")

    result = scan_model_folder(root, include_step=True, include_stl=True)

    assert [item.relative_path for item in result.candidates] == [
        "nested/a.stl",
        "nested/b.stp",
        "z.STEP",
    ]
    assert [item.format for item in result.candidates] == ["stl", "step", "step"]
    stl_only = scan_model_folder(root, include_step=False, include_stl=True)
    assert [item.relative_path for item in stl_only.candidates] == ["nested/a.stl"]
