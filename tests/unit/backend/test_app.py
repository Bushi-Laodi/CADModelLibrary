"""Exercise the real composition entry point without B's production window."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from unittest.mock import Mock
from uuid import uuid4

import pytest
from PyQt6.QtCore import QEventLoop, QObject, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from cad_library import app, config
from cad_library.core.cad import loader
from cad_library.core.rendering import thumbnail
from cad_library.repositories import database
from cad_library.repositories.version_control.database import VersionControlDatabase
from cad_library.contracts import TaskProgress
from cad_library.core.storage.version_control.registration_staging import RegistrationStaging
from cad_library.exceptions import VersionControlError
from cad_library.services import model_service
from cad_library.services.version_control_service import VersionControlService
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
    on_show: Callable[["_Window"], None] | None = None
    on_drain: Callable[["_Window"], None] | None = None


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
        self.p6_service: VersionControlService | None = None
        self.p6_error: str | None = None

    def set_version_control_service(self, service: VersionControlService) -> None:
        self.p6_service = service
        self.harness.events.append("p6-ready")

    def set_version_control_unavailable(self, reason: str) -> None:
        self.p6_error = reason
        self.harness.events.append("p6-unavailable")

    def show(self) -> None:
        self.harness.events.append("show")
        if self.harness.on_show is not None:
            self.harness.on_show(self)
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
        if self.harness.on_drain is not None:
            self.harness.on_drain(self)
        self.shutdown_finished.emit()
        if not self.harness.fail_show and not self.harness.early_exit:
            self._exit_loop()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Harness:
    monkeypatch.setattr(app, "__file__", str(tmp_path / "src" / "cad_library" / "app.py"))
    monkeypatch.delenv("CADMODELLIBRARY_P6_DATA_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    (tmp_path / ".git").write_text("development worktree", encoding="utf-8")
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
        "workflow", "window", "p6-ready", "show", "begin-shutdown", "shutdown-finished",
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


def _development_p6_config(harness: _Harness) -> config.VersionControlConfig:
    return config.VersionControlConfig.resolve(workspace_root=harness.workspace)


class _Task:
    def is_cancelled(self) -> bool:
        return False

    def report_progress(self, progress: TaskProgress) -> None:
        pass


def test_real_p6_recovers_before_show_and_persists_v1_across_launches(harness: _Harness) -> None:
    p6_config = _development_p6_config(harness)
    p6_db = VersionControlDatabase(p6_config)
    staging = RegistrationStaging(p6_config.data_root)
    pending = uuid4().hex
    with p6_db.lifetime(), p6_db.transaction() as connection:
        staging.create(pending)
        connection.execute(
            "INSERT INTO publish_operations VALUES (?, ?, 'register', NULL, ?, 'PREPARED', ?)",
            (pending, uuid4().hex, uuid4().hex, "2026-12-08T00:00:00Z"),
        )
    project = harness.workspace / "project"
    project.mkdir()
    (project / "cad.step").write_bytes(b"raw STEP bytes")
    seen_repo_ids: list[str] = []

    def use_real_service(window: _Window) -> None:
        assert window.p6_error is None
        service = window.p6_service
        assert isinstance(service, VersionControlService)
        assert not staging.path_for(pending).exists()
        if not seen_repo_ids:
            seen_repo_ids.append(service.register_project("工程", project, ("step",), _Task()).repo_id)
        record = service.get_project(seen_repo_ids[0])
        assert record.version_number == 1
        assert service.get_snapshot_files(record.repo_id, record.head_commit_id)[0].relative_path == "cad.step"

    harness.on_show = use_real_service
    assert app.main() == 0
    assert app.main() == 0
    assert p6_db.path == harness.workspace / "data" / "version_control" / "version_control.sqlite3"
    with p6_db.lifetime(), p6_db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM projects").fetchone()[0] == 1


@pytest.mark.parametrize("mode", ["normal", "early-exit", "show-failure"])
def test_p6_lock_is_held_through_window_drain(harness: _Harness, mode: str) -> None:
    p6_config = _development_p6_config(harness)
    harness.fail_show = mode == "show-failure"
    harness.early_exit = mode == "early-exit"
    examined: list[str] = []

    def still_locked(window: _Window) -> None:
        assert window.p6_service is not None
        assert window.p6_service.list_projects() == []
        with pytest.raises(VersionControlError) as error:
            with VersionControlDatabase(p6_config).lifetime():
                pytest.fail("A second writer entered before the window drained.")
        assert error.value.code == "REPOSITORY_BUSY"
        examined.append(harness.events[-1])

    harness.on_show = harness.on_drain = still_locked
    assert app.main() == (1 if harness.fail_show else 0)
    assert examined == ["show", "shutdown-finished"]
    with VersionControlDatabase(p6_config).lifetime():
        pass


def test_busy_p6_explicitly_degrades_and_keeps_p5_usable(harness: _Harness, caplog: pytest.LogCaptureFixture) -> None:
    p6_config = _development_p6_config(harness)

    def expect_degraded(window: _Window) -> None:
        assert window.p6_service is None
        assert window.p6_error is not None and "REPOSITORY_BUSY" in window.p6_error
        p5_service = harness.factories["window"].call_args.args[0]
        assert p5_service.create_category("P5 still available").name == "P5 still available"

    harness.on_show = expect_degraded
    with VersionControlDatabase(p6_config).lifetime():
        assert app.main() == 0
    assert "p6-ready" not in harness.events
    assert "REPOSITORY_BUSY" in caplog.text


def test_recovery_failure_reason_reaches_window_and_releases_lock(harness: _Harness) -> None:
    p6_config = _development_p6_config(harness)
    db = VersionControlDatabase(p6_config)
    with db.lifetime(), db.transaction() as connection:
        connection.execute(
            "INSERT INTO publish_operations VALUES (?, ?, 'register', NULL, ?, 'COMMITTED', ?)",
            (uuid4().hex, uuid4().hex, uuid4().hex, "2026-12-08T00:00:00Z"),
        )

    def expect_degraded(window: _Window) -> None:
        assert window.p6_service is None
        assert window.p6_error is not None and "注册发布状态互相矛盾" in window.p6_error
        with db.lifetime(), db.connect() as connection:
            assert connection.execute("SELECT count(*) FROM publish_operations").fetchone()[0] == 1

    harness.on_show = expect_degraded
    assert app.main() == 0
    assert "p6-ready" not in harness.events


def test_invalid_p6_sqlite_file_is_reported_and_preserved(harness: _Harness) -> None:
    db = VersionControlDatabase(_development_p6_config(harness))
    db.path.parent.mkdir(parents=True)
    existing = b"not a SQLite database"
    db.path.write_bytes(existing)

    def expect_degraded(window: _Window) -> None:
        assert window.p6_service is None
        assert window.p6_error is not None and "REPOSITORY_ERROR" in window.p6_error

    harness.on_show = expect_degraded
    assert app.main() == 0
    assert db.path.read_bytes() == existing


@pytest.mark.parametrize("override", [False, True])
def test_p6_uses_production_root_or_absolute_override(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, override: bool,
) -> None:
    if override:
        root = harness.workspace / "explicit-persistent"
        monkeypatch.setenv("CADMODELLIBRARY_P6_DATA_ROOT", str(root))
    else:
        (harness.workspace / ".git").unlink()
        root = harness.workspace / "localappdata" / "CADModelLibrary" / "version_control"
    assert app.main() == 0
    assert "p6-ready" in harness.events
    assert (root / "version_control.sqlite3").is_file()
    assert not (harness.workspace / "data" / "version_control").exists()
