"""Create and own the desktop application's shared dependencies."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from threading import current_thread, main_thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QApplication

    from cad_library.ui.main_window import MainWindow

_LOG = logging.getLogger(__name__)


def _shutdown_unstarted(shutdown: Callable[[], None], name: str) -> None:
    """Release a constructed component before any window can submit work."""
    try:
        shutdown()
    except Exception as exc:
        _LOG.error("Could not clean up %s during startup (%s).", name, type(exc).__name__)


def _run_window(
    application: QApplication,
    window: MainWindow,
    startup_cleanup: ExitStack,
) -> int:
    from PyQt6.QtCore import QEventLoop

    drained = False
    cleanup_loop = QEventLoop()

    def mark_drained() -> None:
        nonlocal drained
        drained = True
        cleanup_loop.quit()

    window.shutdown_finished.connect(mark_drained)
    # From here the window owns the components. Showing it can start work.
    startup_cleanup.pop_all()
    try:
        window.show()
        return application.exec()
    finally:
        if not drained:
            # A show failure or early loop exit may leave work in flight.
            # Continue dispatching GUI events while the window drains it.
            window.begin_shutdown()
            while not drained:
                cleanup_loop.exec()


def _attach_version_control(window: MainWindow, lifetime: ExitStack, workspace_root: Path) -> None:
    """Install a recovered service, or explicitly disable the P6 workspace."""
    from cad_library.exceptions import VersionControlError

    try:
        from cad_library.config import VersionControlConfig
        from cad_library.services.version_control_service import VersionControlService

        # A Git checkout is a development launch. Installed copies use LOCALAPPDATA.
        development_root = workspace_root if (workspace_root / ".git").exists() else None
        config = VersionControlConfig.resolve(workspace_root=development_root)
        service = lifetime.enter_context(VersionControlService.open(config, require_recovered=True))
    except VersionControlError as exc:
        _LOG.warning("P6 version control initialization failed (%s).", exc.code)
        window.set_version_control_unavailable(f"工程版本管理初始化失败（{exc.code}）：{exc.message}")
    except Exception as exc:
        kind = type(exc).__name__
        _LOG.error("P6 version control initialization failed (%s).", kind)
        window.set_version_control_unavailable(f"工程版本管理初始化发生异常（{kind}），请检查应用日志。")
    else:
        window.set_version_control_service(service)


def main() -> int:
    """Compose one application on the GUI thread and return its exit code."""
    if current_thread() is not main_thread():
        _LOG.error("CADModelLibrary must be started on the main thread.")
        return 1

    stage = "loading Qt"
    try:
        from PyQt6.QtCore import QThread
        from PyQt6.QtWidgets import QApplication

        stage = "loading the Phase 5 main window"
        from cad_library.ui.main_window import MainWindow

        stage = "loading application components"
        from cad_library.config import LibraryConfig
        from cad_library.core.cad.loader import CadLoader
        from cad_library.core.rendering.thumbnail import ThumbnailRenderer
        from cad_library.repositories.database import Database
        from cad_library.services.model_service import ModelService
        from cad_library.ui.thumbnail_workflow import ThumbnailWorkflow
        from cad_library.ui.widgets.model_preview import ModelPreviewWidget

        stage = "preparing QApplication"
        application = QApplication.instance()
        if application is None:
            application = QApplication(sys.argv)
        elif not isinstance(application, QApplication):
            raise RuntimeError("The existing Qt application cannot create widgets.")
        elif (
            application.thread() != QThread.currentThread()
            or QThread.currentThread().loopLevel() != 0
        ):
            raise RuntimeError("The Qt application must be idle on the main thread.")

        # Unlike the UI startup callbacks, P6 remains application-owned until drain.
        with ExitStack() as p6_lifetime, ExitStack() as startup_cleanup:
            stage = "initializing the model library"
            workspace_root = Path(__file__).resolve().parents[2]
            config = LibraryConfig.for_workspace(workspace_root)
            database = Database(config.data_root)
            database.initialize()

            stage = "creating the model service and renderer"
            loader = CadLoader()
            service = ModelService(config, database, loader)
            renderer = ThumbnailRenderer(loader)

            stage = "creating the model preview"
            preview = ModelPreviewWidget(loader)
            startup_cleanup.callback(_shutdown_unstarted, preview.shutdown, "the model preview")

            stage = "creating the thumbnail workflow"
            thumbnails = ThumbnailWorkflow(
                service, renderer, loader, config.staging_dir, service_thread_safe=True,
            )
            startup_cleanup.callback(
                _shutdown_unstarted, thumbnails.shutdown, "the thumbnail workflow",
            )

            stage = "creating the Phase 5 main window"
            window = MainWindow(service, preview, thumbnails)

            stage = "attaching the P6 version control service"
            _attach_version_control(window, p6_lifetime, workspace_root)

            stage = "running the desktop window"
            return _run_window(application, window, startup_cleanup)
    except Exception as exc:
        _LOG.error("Could not run CADModelLibrary while %s (%s).", stage, type(exc).__name__)
        return 1
