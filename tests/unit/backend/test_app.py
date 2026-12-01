"""Exercise the real composition entry point without B's production window."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QEventLoop, QObject, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from cad_library import app, config
from cad_library.core.cad import loader
from cad_library.core.rendering import thumbnail
from cad_library.repositories import database
from cad_library.services import model_service
from cad_library.ui import main_window, thumbnail_workflow
from cad_library.ui.widgets import model_preview


@dataclass
class _Harness:
    workspace: Path
    events: list[str] = field(default_factory=list)
    factories: dict[str, Mock] = field(default_factory=dict)
    exit_code: int = 0
    fail_show: bool = False
    early_exit: bool = False


class _Component:
    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events

    def shutdown(self) -> None:
        self.events.append(f"startup-cleanup:{self.name}")


class _Window(QObject):
    shutdown_finished = pyqtSignal()

    def __init__(self, harness: _Harness) -> None:
        super().__init__()
        self.harness = harness

    def show(self) -> None:
        self.harness.events.append("show")
        if self.harness.fail_show:
            raise RuntimeError("Simulated show failure")
        if self.harness.early_exit:
            QTimer.singleShot(0, self._exit_loop)
        else:
            QTimer.singleShot(0, self.begin_shutdown)

    def _exit_loop(self) -> None:
        QApplication.exit(self.harness.exit_code)

    def begin_shutdown(self) -> None:
        self.harness.events.append("begin-shutdown")
        QTimer.singleShot(0, self._finish)

    def _finish(self) -> None:
        # Both normal completion and recovery need ordinary GUI event delivery.
        assert QThread.currentThread().loopLevel() > 0
        self.harness.events.append("shutdown-finished")
        self.shutdown_finished.emit()
        if not self.harness.fail_show and not self.harness.early_exit:
            self._exit_loop()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Harness:
    monkeypatch.setattr(app, "__file__", str(tmp_path / "src" / "cad_library" / "app.py"))
    state = _Harness(tmp_path)

    def track(owner: object, attr: str, key: str, factory: Callable[..., object]) -> None:
        def build(*args: object, **kwargs: object) -> object:
            state.events.append(key)
            return factory(*args, **kwargs)

        state.factories[key] = Mock(side_effect=build)
        monkeypatch.setattr(owner, attr, state.factories[key], raising=False)

    class RecordingDatabase(database.Database):
        def initialize(self) -> None:
            state.events.append("initialize")
            super().initialize()

    track(config.LibraryConfig, "for_workspace", "config", config.LibraryConfig.for_workspace)
    track(database, "Database", "database", RecordingDatabase)
    track(loader, "CadLoader", "loader", loader.CadLoader)
    track(model_service, "ModelService", "service", model_service.ModelService)
    track(thumbnail, "ThumbnailRenderer", "renderer", thumbnail.ThumbnailRenderer)
    track(
        model_preview, "ModelPreviewWidget", "preview",
        lambda loader: _Component("preview", state.events),
    )
    track(
        thumbnail_workflow, "ThumbnailWorkflow", "workflow",
        lambda service, renderer, loader, staging_dir, *, service_thread_safe:
            _Component("workflow", state.events),
    )
    track(main_window, "MainWindow", "window", lambda service, preview, workflow: _Window(state))
    return state


def test_main_builds_one_shared_graph_and_returns_event_loop_status(harness: _Harness) -> None:
    harness.exit_code = 17

    assert app.main() == 17
    assert harness.events == [
        "config", "database", "initialize", "loader", "service", "renderer", "preview",
        "workflow", "window", "show", "begin-shutdown", "shutdown-finished",
    ]
    assert all(factory.call_count == 1 for factory in harness.factories.values())

    data_root = harness.workspace / "data"
    harness.factories["config"].assert_called_once_with(harness.workspace)
    harness.factories["database"].assert_called_once_with(data_root)
    app_config, app_database, cad_loader = harness.factories["service"].call_args.args
    app_service, preview, workflow = harness.factories["window"].call_args.args
    shared_service, renderer, thumbnail_loader, staging_dir = harness.factories["workflow"].call_args.args
    assert app_config.data_root == data_root
    assert app_database.path == data_root / "database" / "library.sqlite3"
    assert app_service is shared_service
    assert renderer.options.size == (256, 256)
    assert cad_loader is thumbnail_loader
    harness.factories["preview"].assert_called_once_with(cad_loader)
    harness.factories["renderer"].assert_called_once_with(cad_loader)
    assert staging_dir == app_config.staging_dir == data_root / "staging"
    assert harness.factories["workflow"].call_args.kwargs == {"service_thread_safe": True}
    assert isinstance(preview, _Component) and preview.name == "preview"
    assert isinstance(workflow, _Component) and workflow.name == "workflow"
    assert not staging_dir.exists()

    with closing(sqlite3.connect(app_database.path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
        )
        assert {row[0] for row in tables} == {"cad_models", "categories", "tags", "model_tags"}


def test_failed_database_initialization_stops_ui_construction(
    harness: _Harness, caplog: pytest.LogCaptureFixture,
) -> None:
    data_root = harness.workspace / "data"
    data_root.mkdir()
    (data_root / "database").write_text("Existing file", encoding="utf-8")

    assert app.main() == 1
    assert harness.events == ["config", "database", "initialize"]
    assert (data_root / "database").read_text(encoding="utf-8") == "Existing file"
    assert "initializing the model library (RepositoryError)" in caplog.text


@pytest.mark.parametrize(
    ("failing_factory", "expected_cleanup"),
    [
        ("workflow", ["startup-cleanup:preview"]),
        ("window", ["startup-cleanup:workflow", "startup-cleanup:preview"]),
    ],
)
def test_partial_startup_cleans_only_constructed_components(
    harness: _Harness, failing_factory: str, expected_cleanup: list[str],
) -> None:
    harness.factories[failing_factory].side_effect = RuntimeError("Simulated construction failure")

    assert app.main() == 1
    assert "show" not in harness.events
    assert harness.events[-len(expected_cleanup):] == expected_cleanup


def test_show_failure_drains_the_window_via_gui_events(harness: _Harness) -> None:
    harness.fail_show = True

    assert app.main() == 1
    assert harness.events[-3:] == ["show", "begin-shutdown", "shutdown-finished"]
    assert not any(event.startswith("startup-cleanup") for event in harness.events)


def test_early_event_loop_exit_drains_before_returning_status(harness: _Harness) -> None:
    harness.early_exit = True
    harness.exit_code = 23

    assert app.main() == 23
    assert harness.events[-3:] == ["show", "begin-shutdown", "shutdown-finished"]
    assert not any(event.startswith("startup-cleanup") for event in harness.events)


def test_repeated_runs_reuse_idle_qapplication_but_create_fresh_dependencies(
    harness: _Harness,
) -> None:
    application = QApplication.instance() or QApplication([])

    assert app.main() == 0
    first_service = harness.factories["window"].call_args.args[0]
    first_service.create_category("Retained")
    assert app.main() == 0
    second_service = harness.factories["window"].call_args.args[0]
    assert second_service is not first_service
    assert [category.name for category in second_service.list_categories()] == ["Retained"]
    assert QApplication.instance() is application
    assert harness.events.count("shutdown-finished") == 2
    assert all(factory.call_count == 2 for factory in harness.factories.values())


def test_main_rejects_start_inside_an_active_qt_loop(harness: _Harness) -> None:
    application = QApplication.instance() or QApplication([])
    loop = QEventLoop()
    results: list[int] = []

    def attempt_start() -> None:
        results.append(app.main())
        loop.quit()

    QTimer.singleShot(0, attempt_start)
    loop.exec()

    assert results == [1]
    assert harness.events == []
    assert QApplication.instance() is application


def test_missing_frontend_reports_failure_without_creating_a_library(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delattr(main_window, "MainWindow")

    assert app.main() == 1
    assert "loading the Phase 5 main window (ImportError)" in caplog.text
    assert harness.events == []
    assert not (harness.workspace / "data").exists()
