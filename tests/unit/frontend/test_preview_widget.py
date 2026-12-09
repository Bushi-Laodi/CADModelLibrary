from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication
from vtkmodules.vtkCommonDataModel import vtkPolyData

from cad_library.core.cad import CadLoader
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


def _wait_for_signal(signal: Any, trigger: Any, timeout_ms: int = 10000) -> tuple[Any, ...]:
    """Run a local Qt event loop until ``signal`` fires or timeout expires."""
    captured: list[tuple[Any, ...]] = []
    loop = QEventLoop()

    def _slot(*args: Any) -> None:
        captured.append(args)
        loop.quit()

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    signal.connect(_slot)
    try:
        timer.start(timeout_ms)
        trigger()
        if not captured:
            loop.exec()
    finally:
        timer.stop()
        try:
            signal.disconnect(_slot)
        except TypeError:
            pass

    if not captured:
        raise TimeoutError(f"Signal did not fire within {timeout_ms}ms.")
    return captured[0]


def test_create_preview_widget(qapp: QApplication) -> None:
    widget = ModelPreviewWidget(CadLoader())
    try:
        widget.resize(300, 300)
        widget.show()
        qapp.processEvents()

        assert widget.state == "idle"
        assert widget.status_text == ""
        assert widget.has_model() is False
        assert widget.current_source is None
        assert widget.scene.renderer.GetActors().GetNumberOfItems() == 0
    finally:
        widget.shutdown()
        widget.close()
        qapp.processEvents()


def test_load_step_and_stl_and_switch_models(qapp: QApplication) -> None:
    widget = ModelPreviewWidget(CadLoader())
    try:
        widget.resize(300, 300)
        widget.show()
        qapp.processEvents()

        # 1. Load STEP
        (loaded_step,) = _wait_for_signal(
            widget.load_finished, lambda: widget.load_model(FIXTURE_STEP)
        )
        assert loaded_step == FIXTURE_STEP
        assert widget.state == "showing"
        assert widget.status_text == ""
        assert widget.has_model() is True
        assert widget.current_source == FIXTURE_STEP
        assert widget.scene.renderer.GetActors().GetNumberOfItems() == 1

        # 2. Switch to STL
        (loaded_stl,) = _wait_for_signal(
            widget.load_finished, lambda: widget.load_model(FIXTURE_STL)
        )
        assert loaded_stl == FIXTURE_STL
        assert widget.state == "showing"
        assert widget.has_model() is True
        assert widget.current_source == FIXTURE_STL
        assert widget.scene.renderer.GetActors().GetNumberOfItems() == 1

        # 3. Direct set_polydata
        pd = CadLoader().load_polydata(FIXTURE_STEP)
        widget.set_polydata(pd)
        assert widget.state == "showing"
        assert widget.has_model() is True
        assert widget.current_source is None
        assert widget.scene.renderer.GetActors().GetNumberOfItems() == 1
    finally:
        widget.shutdown()
        widget.close()
        qapp.processEvents()


def test_clear_and_reset_camera(qapp: QApplication) -> None:
    widget = ModelPreviewWidget(CadLoader())
    try:
        widget.resize(300, 300)
        widget.show()
        qapp.processEvents()

        _wait_for_signal(widget.load_finished, lambda: widget.load_model(FIXTURE_STEP))
        assert widget.has_model() is True

        # Perturb camera focal point then reset_camera.
        camera = widget.scene.renderer.GetActiveCamera()
        camera.SetFocalPoint(999.0, 999.0, 999.0)
        widget.reset_camera()
        assert camera.GetFocalPoint() == pytest.approx((20.0, 15.0, 10.0), abs=1e-2)

        # Clear model and verify idempotency.
        widget.clear()
        assert widget.state == "idle"
        assert widget.has_model() is False
        assert widget.current_source is None
        assert widget.scene.renderer.GetActors().GetNumberOfItems() == 0

        widget.clear()
        assert widget.has_model() is False
    finally:
        widget.shutdown()
        widget.close()
        qapp.processEvents()


def test_rapid_model_switching_discards_stale_request(qapp: QApplication) -> None:
    """First request is intentionally slow; second fast request must win."""
    real_loader = CadLoader()
    first_started = threading.Event()
    release_first = threading.Event()

    class _ControlledLoader(CadLoader):
        def load_polydata(self, source: Path) -> vtkPolyData:
            if source == FIXTURE_STEP:
                first_started.set()
                release_first.wait(timeout=5.0)
            return real_loader.load_polydata(source)

    widget = ModelPreviewWidget(_ControlledLoader())
    finished_sources: list[Path] = []
    widget.load_finished.connect(finished_sources.append)

    try:
        widget.resize(300, 300)
        widget.show()
        qapp.processEvents()

        widget.load_model(FIXTURE_STEP)
        assert widget.state == "loading"
        assert FIXTURE_STEP.name in widget.status_text
        assert first_started.wait(timeout=3.0)

        # Fire second request while first is still running.
        (second_loaded,) = _wait_for_signal(
            widget.load_finished, lambda: widget.load_model(FIXTURE_STL)
        )
        assert second_loaded == FIXTURE_STL
        assert widget.current_source == FIXTURE_STL

        # Now let the stale first request finish and pump the event loop.
        release_first.set()
        time.sleep(0.1)
        qapp.processEvents()

        # Stale STEP result must have been discarded.
        assert finished_sources == [FIXTURE_STL]
        assert widget.current_source == FIXTURE_STL
        assert widget.state == "showing"
    finally:
        release_first.set()
        widget.shutdown()
        widget.close()
        qapp.processEvents()


def test_load_failure_shows_error_without_abs_path(
    qapp: QApplication, tmp_path: Path
) -> None:
    bad_file = tmp_path / "broken_part.step"
    bad_file.write_text("not a step file")

    widget = ModelPreviewWidget(CadLoader())
    try:
        widget.resize(300, 300)
        widget.show()
        qapp.processEvents()

        failed_path, error_msg = _wait_for_signal(
            widget.load_failed, lambda: widget.load_model(bad_file)
        )
        assert failed_path == bad_file
        assert "broken_part.step" in error_msg
        assert str(tmp_path) not in error_msg
        assert widget.state == "error"
        assert widget.status_text == error_msg
        assert widget.has_model() is False
        assert widget.current_source is None
    finally:
        widget.shutdown()
        widget.close()
        qapp.processEvents()


def test_close_and_shutdown_release_resources_and_block_new_loads(
    qapp: QApplication,
) -> None:
    widget = ModelPreviewWidget(CadLoader())
    widget.resize(250, 250)
    widget.show()
    qapp.processEvents()

    _wait_for_signal(widget.load_finished, lambda: widget.load_model(FIXTURE_STL))
    assert widget.has_model() is True

    widget.close()
    qapp.processEvents()

    assert widget.state == "shutdown"
    assert widget.has_model() is False

    # Idempotent shutdown / clear / reset_camera after close.
    widget.shutdown()
    widget.clear()
    widget.reset_camera()

    with pytest.raises(RuntimeError):
        widget.load_model(FIXTURE_STEP)

    with pytest.raises(TypeError):
        widget.load_model("not_a_path")  # type: ignore[arg-type]


def test_repeated_create_and_destroy_preview_widgets(qapp: QApplication) -> None:
    loader = CadLoader()
    for idx in range(5):
        widget = ModelPreviewWidget(loader)
        widget.resize(220, 220)
        widget.show()
        qapp.processEvents()

        target = FIXTURE_STEP if idx % 2 == 0 else FIXTURE_STL
        (loaded,) = _wait_for_signal(
            widget.load_finished, lambda t=target: widget.load_model(t)
        )
        assert loaded == target
        assert widget.has_model() is True

        widget.shutdown()
        widget.close()
        widget.deleteLater()
        qapp.processEvents()


def test_finalize_hides_interactor_and_prevents_post_finalize_paint_or_context_recreation(
    qapp: QApplication,
) -> None:
    """After Finalize, the hidden QVTK interactor must not repaint or recreate GL context."""
    from PyQt6.QtCore import QEvent, QObject

    class _PaintSpy(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.paint_count = 0

        def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # type: ignore[override]
            if event.type() == QEvent.Type.Paint:
                self.paint_count += 1
            return False

    widget = ModelPreviewWidget(CadLoader())
    interactor = widget._interactor
    assert interactor is not None
    render_window = interactor.GetRenderWindow()
    assert render_window is not None

    paint_spy = _PaintSpy()
    render_starts = 0
    observer_tag: int | None = None

    def _on_render_start(_caller: Any, _event: str) -> None:
        nonlocal render_starts
        render_starts += 1

    try:
        widget.resize(260, 260)
        widget.show()
        qapp.processEvents()

        _wait_for_signal(widget.load_finished, lambda: widget.load_model(FIXTURE_STL))
        assert widget.has_model() is True
        assert interactor.isVisible() is True

        # Trigger async shutdown (same path used by MainWindow closing)
        _wait_for_signal(widget.shutdown_finished, widget.begin_shutdown)

        assert widget.state == "shutdown"
        assert widget._interactor is None
        assert interactor.isHidden() is True
        assert interactor.isVisible() is False

        # Watch for any late paint events or VTK renders after Finalize()
        interactor.installEventFilter(paint_spy)
        observer_tag = render_window.AddObserver("StartEvent", _on_render_start)

        # Force widget & interactor updates while parent window is still shown
        widget.resize(300, 300)
        widget.update()
        widget.repaint()
        interactor.update()
        qapp.processEvents()

        assert paint_spy.paint_count == 0
        assert render_starts == 0
        assert render_window.GetGenericContext() is None
    finally:
        if observer_tag is not None:
            render_window.RemoveObserver(observer_tag)
        interactor.removeEventFilter(paint_spy)
        widget.close()
        widget.deleteLater()
        qapp.processEvents()
