"""Top-level P6 project version control workspace integrating list and detail views."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QShowEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import CommitDetail, CommitRecord, ProjectRecord, VersionControlPort
from cad_library.ui.version_control.controller import VersionControlController
from cad_library.ui.version_control.dialogs import (
    CompareVersionsDialog,
    ExportVersionDialog,
    FileTypesDialog,
    RebindProjectDialog,
    RegisterProjectDialog,
    ScanChangesDialog,
    SnapshotDialog,
    VerifyRepositoryDialog,
)
from cad_library.ui.version_control.project_list import ProjectListPage
from cad_library.ui.version_control.project_page import ProjectVersionPage

logger = logging.getLogger(__name__)

WorkspaceView = Literal["list", "project", "unavailable"]


def _load_p6_stylesheet() -> str:
    qss_path = Path(__file__).resolve().parents[4] / "resources" / "styles" / "p6_theme.qss"
    try:
        if qss_path.is_file():
            return qss_path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("Could not read P6 stylesheet at %s", qss_path.name)
    return ""


class VersionControlWorkspace(QWidget):
    """Self-contained P6 module widget hosted inside ``MainWindow``.

    Owns its breadcrumb navigation bar, ``ProjectListPage``, ``ProjectVersionPage``,
    status footer, and ``VersionControlController``.
    """

    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: VersionControlPort | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("P6Workspace")
        stylesheet = _load_p6_stylesheet()
        if stylesheet:
            self.setStyleSheet(stylesheet)

        self._service: VersionControlPort | None = service
        self._controller: VersionControlController | None = (
            VersionControlController(service, parent=self) if service is not None else None
        )
        self._current_view: WorkspaceView = "list"
        self._initial_load_started: bool = False
        self._unavailable_reason: str | None = None
        self._projects_count: int = 0
        self._register_dialog: RegisterProjectDialog | None = None
        self._file_types_dialog: FileTypesDialog | None = None
        self._scan_dialog: ScanChangesDialog | None = None
        self._closing_scan_dialogs: set[ScanChangesDialog] = set()
        self._snapshot_dialog: SnapshotDialog | None = None
        self._compare_dialog: CompareVersionsDialog | None = None
        self._export_dialog: ExportVersionDialog | None = None
        self._closing_export_dialogs: set[ExportVersionDialog] = set()
        self._rebind_dialog: RebindProjectDialog | None = None
        self._closing_rebind_dialogs: set[RebindProjectDialog] = set()
        self._verify_dialog: VerifyRepositoryDialog | None = None
        self._closing_verify_dialogs: set[VerifyRepositoryDialog] = set()
        self._pending_commit_notice: str | None = None
        self._pending_commit_project_ok: bool = False
        self._pending_commit_history_ok: bool = False
        self._pending_commit_refresh_error: str | None = None
        self._controller_shutdown_done: bool = False
        self._preview_shutdown_done: bool = False
        self._shutdown_emitted: bool = False
        self._unattached_shutdown_emitted: bool = False

        self._build_ui()
        self._project_page.preview_panel.set_service(self._service)
        self._connect_signals()
        if self._service is None:
            self.show_unavailable("工程版本管理服务尚未连接。")

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Breadcrumb navigation bar (aligned with p6-ui-mockup.html)
        nav_bar = QFrame(self)
        nav_bar.setObjectName("P6NavBar")
        nav_layout = QHBoxLayout(nav_bar)
        nav_layout.setContentsMargins(20, 10, 20, 10)
        nav_layout.setSpacing(10)

        self._back_btn = QPushButton("← 返回", nav_bar)
        self._back_btn.setObjectName("P6NavButton")
        self._back_btn.clicked.connect(self.show_project_list)
        self._back_btn.hide()
        nav_layout.addWidget(self._back_btn)

        root_crumb = QLabel("工程版本管理", nav_bar)
        root_crumb.setObjectName("P6Breadcrumb")
        nav_layout.addWidget(root_crumb)

        self._project_crumb = QLabel("", nav_bar)
        self._project_crumb.setObjectName("P6BreadcrumbMuted")
        self._project_crumb.hide()
        nav_layout.addWidget(self._project_crumb)

        nav_layout.addStretch(1)
        layout.addWidget(nav_bar)

        # Stacked content pages
        self._stack = QStackedWidget(self)
        self._project_list_page = ProjectListPage(self._stack)
        self._project_page = ProjectVersionPage(self._stack)
        self._unavailable_page = self._build_unavailable_page(self._stack)
        self._stack.addWidget(self._project_list_page)
        self._stack.addWidget(self._project_page)
        self._stack.addWidget(self._unavailable_page)
        layout.addWidget(self._stack, stretch=1)

        # Subtle bottom status footer
        footer = QFrame(self)
        footer.setObjectName("P6StatusFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(20, 7, 20, 7)
        self._footer_label = QLabel("就绪", footer)
        self._footer_label.setObjectName("P6CardMeta")
        footer_layout.addWidget(self._footer_label)
        footer_layout.addStretch(1)
        layout.addWidget(footer)

    def _build_unavailable_page(self, parent: QWidget) -> QWidget:
        page = QWidget(parent)
        page.setObjectName("P6UnavailablePage")
        vlayout = QVBoxLayout(page)
        vlayout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vlayout.setContentsMargins(40, 40, 40, 40)
        vlayout.setSpacing(12)

        title = QLabel("工程版本管理服务当前不可用", page)
        title.setObjectName("P6SectionTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vlayout.addWidget(title)

        self._unavailable_reason_label = QLabel("", page)
        self._unavailable_reason_label.setObjectName("P6ErrorText")
        self._unavailable_reason_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._unavailable_reason_label.setWordWrap(True)
        vlayout.addWidget(self._unavailable_reason_label)

        hint = QLabel(
            "模型库功能不受影响，可继续正常使用。请检查存储目录权限或版本库状态后重试。",
            page,
        )
        hint.setObjectName("P6Subtitle")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setWordWrap(True)
        vlayout.addWidget(hint)
        return page

    def _connect_signals(self) -> None:
        self._project_list_page.project_selected.connect(self.open_project)
        self._project_list_page.refresh_requested.connect(self.refresh_projects)
        self._project_list_page.new_project_requested.connect(self.open_register_dialog)

        self._project_page.refresh_requested.connect(self._on_project_refresh_requested)
        self._project_page.file_types_requested.connect(self.open_file_types_dialog)
        self._project_page.scan_requested.connect(self.open_scan_dialog)
        self._project_page.rebind_requested.connect(self.open_rebind_dialog)
        self._project_page.compare_requested.connect(self.open_compare_dialog)
        self._project_page.verify_requested.connect(self.open_verify_dialog)
        self._project_page.commit_expand_requested.connect(self._on_commit_expand_requested)
        self._project_page.commit_retry_requested.connect(self._on_commit_retry_requested)
        self._project_page.snapshot_requested.connect(self.open_snapshot_dialog)
        self._project_page.export_requested.connect(self.open_export_dialog)
        self._project_page.preview_panel.shutdown_finished.connect(
            self._on_preview_shutdown_finished
        )

        if self._controller is None:
            return

        self._controller.projects_loading.connect(self._on_projects_loading)
        self._controller.projects_loaded.connect(self._on_projects_loaded)
        self._controller.projects_failed.connect(self._on_projects_failed)

        self._controller.project_loading.connect(self._on_project_loading)
        self._controller.project_loaded.connect(self._on_project_loaded)
        self._controller.project_failed.connect(self._on_project_failed)

        self._controller.history_loaded.connect(self._on_history_loaded)
        self._controller.history_failed.connect(self._on_history_failed)

        self._controller.commit_detail_loading.connect(self._on_commit_detail_loading)
        self._controller.commit_detail_loaded.connect(self._on_commit_detail_loaded)
        self._controller.commit_detail_failed.connect(self._on_commit_detail_failed)

        self._controller.register_succeeded.connect(self._on_register_succeeded)
        self._controller.file_types_updated.connect(self._on_file_types_updated)
        self._controller.commit_succeeded.connect(self._on_commit_succeeded)
        self._controller.rebind_confirm_succeeded.connect(self._on_rebind_confirmed)
        self._controller.repo_busy_changed.connect(self._on_repo_busy_changed)

        self._controller.shutdown_finished.connect(self._on_controller_shutdown_finished)

    # ------------------------------------------------------------ Public API

    @property
    def service(self) -> VersionControlPort | None:
        return self._service

    @property
    def controller(self) -> VersionControlController | None:
        return self._controller

    @property
    def project_list_page(self) -> ProjectListPage:
        return self._project_list_page

    @property
    def project_page(self) -> ProjectVersionPage:
        return self._project_page

    @property
    def current_view(self) -> WorkspaceView:
        return self._current_view

    @property
    def is_shutdown(self) -> bool:
        if self._controller is None:
            return self._unattached_shutdown_emitted and self._project_page.preview_panel.is_shutdown
        return self._controller.is_shutdown and self._project_page.preview_panel.is_shutdown

    @property
    def is_unavailable(self) -> bool:
        return self._unavailable_reason is not None

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable_reason

    def show_unavailable(self, reason: str) -> None:
        """Enter explicit P6 degraded/unavailable mode without loading mock data."""
        normalized = reason.strip() or "工程版本管理初始化失败。"
        self._unavailable_reason = normalized
        self._initial_load_started = True
        self._current_view = "unavailable"
        self._pending_commit_notice = None
        self._dismiss_scan_dialog()
        self._dismiss_snapshot_dialog()
        self._dismiss_compare_dialog()
        self._dismiss_export_dialog()
        self._dismiss_rebind_dialog()
        self._dismiss_verify_dialog()
        self._project_page.preview_panel.clear()
        if self._register_dialog is not None:
            self._register_dialog.trigger_cancel()
        if self._file_types_dialog is not None:
            self._file_types_dialog.reject()
        if self._controller is not None:
            self._controller.leave_project()
        self._back_btn.hide()
        self._project_crumb.hide()
        self._unavailable_reason_label.setText(normalized)
        self._stack.setCurrentWidget(self._unavailable_page)
        self._footer_label.setText("版本管理服务不可用（已降级，模型库不受影响）")

    def ensure_loaded(self) -> None:
        if self.is_unavailable:
            return
        if not self._initial_load_started:
            self._initial_load_started = True
            self.refresh_projects()

    def refresh_projects(self) -> None:
        if self.is_unavailable or self._controller is None:
            return
        self._controller.load_projects()

    def _dismiss_scan_dialog(self, *, keep_repo_id: str | None = None) -> None:
        if self._scan_dialog is None:
            return
        if keep_repo_id is not None and self._scan_dialog.repo_id == keep_repo_id:
            return
        old_dialog = self._scan_dialog
        self._scan_dialog = None
        self._closing_scan_dialogs.add(old_dialog)
        old_dialog.cancel_and_close()

    def _dismiss_snapshot_dialog(self) -> None:
        if self._snapshot_dialog is not None:
            self._snapshot_dialog.close()

    def _dismiss_compare_dialog(self) -> None:
        if self._compare_dialog is not None:
            self._compare_dialog.close()

    def _dismiss_export_dialog(self) -> None:
        if self._export_dialog is None:
            return
        old_dialog = self._export_dialog
        self._export_dialog = None
        self._closing_export_dialogs.add(old_dialog)
        old_dialog.cancel_and_close()

    def _dismiss_rebind_dialog(self) -> None:
        if self._rebind_dialog is None:
            return
        old_dialog = self._rebind_dialog
        self._rebind_dialog = None
        self._closing_rebind_dialogs.add(old_dialog)
        old_dialog.cancel_and_close()

    def _dismiss_verify_dialog(self) -> None:
        if self._verify_dialog is None:
            return
        old_dialog = self._verify_dialog
        self._verify_dialog = None
        self._closing_verify_dialogs.add(old_dialog)
        old_dialog.cancel_and_close()

    def show_project_list(self) -> None:
        if self.is_unavailable or self._controller is None:
            return
        self._dismiss_scan_dialog()
        self._dismiss_snapshot_dialog()
        self._dismiss_compare_dialog()
        self._dismiss_export_dialog()
        self._dismiss_rebind_dialog()
        self._dismiss_verify_dialog()
        self._project_page.preview_panel.clear()
        self._pending_commit_notice = None
        self._current_view = "list"
        self._controller.leave_project()
        self._back_btn.hide()
        self._project_crumb.hide()
        self._stack.setCurrentWidget(self._project_list_page)
        self._footer_label.setText(f"{self._projects_count} 个工程")

    def open_project(self, repo_id: str) -> None:
        if self.is_unavailable or self._controller is None:
            return
        self._dismiss_scan_dialog(keep_repo_id=repo_id)
        self._dismiss_snapshot_dialog()
        self._dismiss_compare_dialog()
        self._dismiss_export_dialog()
        self._dismiss_rebind_dialog()
        self._dismiss_verify_dialog()
        self._project_page.preview_panel.clear()
        self._pending_commit_notice = None
        self._current_view = "project"
        self._back_btn.show()
        self._project_crumb.setText("› 正在加载...")
        self._project_crumb.show()
        self._stack.setCurrentWidget(self._project_page)
        self._controller.open_project(repo_id)

    def _on_project_refresh_requested(self, repo_id: str) -> None:
        if self.is_unavailable or self._controller is None:
            return
        if self._controller.active_repo_id == repo_id:
            self._pending_commit_refresh_error = None
            self._pending_commit_project_ok = False
            self._pending_commit_history_ok = False
            self._controller.refresh_active_project(repo_id)
        else:
            self.open_project(repo_id)

    def open_register_dialog(
        self,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
    ) -> RegisterProjectDialog | None:
        """Open the new project registration dialog."""
        if self.is_unavailable or self._controller is None:
            return None
        if self._register_dialog is not None and self._register_dialog.isVisible():
            self._register_dialog.raise_()
            self._register_dialog.activateWindow()
            return self._register_dialog

        dialog = RegisterProjectDialog(
            self._controller,
            directory_picker=directory_picker,
            parent=self,
        )
        dialog.finished.connect(self._on_register_dialog_closed)
        self._register_dialog = dialog
        dialog.show()
        return dialog

    def _on_register_dialog_closed(self, _result: int) -> None:
        self._register_dialog = None

    def _on_register_succeeded(
        self, _task_id: int, commit: CommitRecord, origin_still_active: bool
    ) -> None:
        self.refresh_projects()
        if origin_still_active and not self._controller.is_closing:
            self.open_project(commit.repo_id)
        else:
            self._footer_label.setText(f"工程注册完成（V{commit.version_number}），已刷新列表")

    def open_file_types_dialog(self, _repo_id: str | None = None) -> FileTypesDialog | None:
        """Open the file type configuration dialog for the active project."""
        if self.is_unavailable or self._controller is None:
            return None
        project = self._project_page.project
        if project is None or self._controller.is_repo_busy(project.repo_id):
            return None
        if self._file_types_dialog is not None and self._file_types_dialog.isVisible():
            self._file_types_dialog.raise_()
            self._file_types_dialog.activateWindow()
            return self._file_types_dialog

        dialog = FileTypesDialog(self._controller, project, parent=self)
        dialog.finished.connect(self._on_file_types_dialog_closed)
        self._file_types_dialog = dialog
        dialog.show()
        return dialog

    def _on_file_types_dialog_closed(self, _result: int) -> None:
        self._file_types_dialog = None

    def _on_file_types_updated(
        self, repo_id: str, project: ProjectRecord, _config_gen: int
    ) -> None:
        if self._scan_dialog is not None and self._scan_dialog.repo_id == repo_id:
            self._scan_dialog.invalidate_results(
                "文件类型配置已更新，旧扫描结果已清除，请重新扫描。"
            )
        if self._controller.active_repo_id == repo_id:
            self._project_page.set_project(project)
            self._footer_label.setText(
                f"{project.name} · 文件类型配置已更新，旧扫描结果已清除"
            )
        self.refresh_projects()

    def open_scan_dialog(self, _repo_id: str | None = None) -> ScanChangesDialog | None:
        """Open the workspace scan dialog for the active project."""
        if self.is_unavailable or self._controller is None:
            return None
        project = self._project_page.project
        if project is None or self._controller.is_repo_busy(project.repo_id):
            return None
        if self._scan_dialog is not None and self._scan_dialog.isVisible():
            self._scan_dialog.raise_()
            self._scan_dialog.activateWindow()
            return self._scan_dialog

        dialog = ScanChangesDialog(
            self._controller, project.repo_id, project.name, parent=self
        )
        dialog.finished.connect(
            lambda _res, dlg=dialog: self._on_scan_dialog_closed(dlg)
        )
        self._scan_dialog = dialog
        dialog.show()
        return dialog

    def _on_scan_dialog_closed(self, dialog: ScanChangesDialog) -> None:
        if self._scan_dialog is dialog:
            self._scan_dialog = None
        self._closing_scan_dialogs.discard(dialog)

    def open_snapshot_dialog(
        self, repo_id: str, commit_id: str, version_number: int
    ) -> SnapshotDialog | None:
        """Open the read-only full snapshot file list dialog for ``(repo_id, commit_id)``."""
        if self.is_unavailable or self._controller is None:
            return None
        if self._snapshot_dialog is not None:
            self._snapshot_dialog.close()
        dialog = SnapshotDialog(
            self._controller, repo_id, commit_id, version_number, parent=self
        )
        dialog.file_selected.connect(self._on_snapshot_file_selected)
        dialog.finished.connect(self._on_snapshot_dialog_closed)
        self._snapshot_dialog = dialog
        dialog.show()
        return dialog

    def _on_snapshot_file_selected(
        self,
        repo_id: str,
        commit_id: str,
        version_label: str,
        relative_path: str,
        status: str,
    ) -> None:
        if self._controller is not None and self._controller.active_repo_id == repo_id:
            self._project_page.preview_panel.load_historical_file(
                repo_id, commit_id, relative_path, version_label, status
            )

    def _on_snapshot_dialog_closed(self, _result: int) -> None:
        self._snapshot_dialog = None

    def open_compare_dialog(
        self, _repo_id: str | None = None
    ) -> CompareVersionsDialog | None:
        """Open the read-only version comparison dialog for the active project."""
        if self.is_unavailable or self._controller is None:
            return None
        repo_id = self._controller.active_repo_id
        commits = self._project_page.commits
        if repo_id is None or len(commits) < 2:
            return None
        if self._compare_dialog is not None and self._compare_dialog.isVisible():
            self._compare_dialog.raise_()
            self._compare_dialog.activateWindow()
            return self._compare_dialog
        project_name = (
            self._project_page.project.name
            if self._project_page.project is not None
            else repo_id
        )
        dialog = CompareVersionsDialog(
            self._controller, repo_id, project_name, commits, parent=self
        )
        dialog.finished.connect(self._on_compare_dialog_closed)
        self._compare_dialog = dialog
        dialog.show()
        return dialog

    def _on_compare_dialog_closed(self, _result: int) -> None:
        self._compare_dialog = None

    def open_export_dialog(
        self,
        repo_id: str,
        commit_id: str,
        version_number: int,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
    ) -> ExportVersionDialog | None:
        """Open the full-version export dialog for ``(repo_id, commit_id)``."""
        if self.is_unavailable or self._controller is None:
            return None
        self._dismiss_export_dialog()
        project_name = (
            self._project_page.project.name
            if self._project_page.project is not None
            else repo_id
        )
        dialog = ExportVersionDialog(
            self._controller,
            repo_id,
            project_name,
            commit_id,
            version_number,
            directory_picker=directory_picker,
            parent=self,
        )
        dialog.finished.connect(
            lambda _res, dlg=dialog: self._on_export_dialog_closed(dlg)
        )
        self._export_dialog = dialog
        dialog.show()
        return dialog

    def _on_export_dialog_closed(self, dialog: ExportVersionDialog) -> None:
        if self._export_dialog is dialog:
            self._export_dialog = None
        self._closing_export_dialogs.discard(dialog)

    def open_rebind_dialog(
        self,
        _repo_id: str | None = None,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
    ) -> RebindProjectDialog | None:
        """Open the rebind directory dialog for the active project."""
        if self.is_unavailable or self._controller is None:
            return None
        project = self._project_page.project
        if project is None or self._controller.is_repo_busy(project.repo_id):
            return None
        if self._rebind_dialog is not None and self._rebind_dialog.isVisible():
            self._rebind_dialog.raise_()
            self._rebind_dialog.activateWindow()
            return self._rebind_dialog
        dialog = RebindProjectDialog(
            self._controller,
            project,
            directory_picker=directory_picker,
            parent=self,
        )
        dialog.finished.connect(
            lambda _res, dlg=dialog: self._on_rebind_dialog_closed(dlg)
        )
        self._rebind_dialog = dialog
        dialog.show()
        return dialog

    def _on_rebind_dialog_closed(self, dialog: RebindProjectDialog) -> None:
        if self._rebind_dialog is dialog:
            self._rebind_dialog = None
        self._closing_rebind_dialogs.discard(dialog)

    def _on_rebind_confirmed(
        self,
        _task_id: int,
        repo_id: str,
        project: ProjectRecord,
        origin_still_active: bool,
    ) -> None:
        if self._scan_dialog is not None and self._scan_dialog.repo_id == repo_id:
            self._scan_dialog.invalidate_results(
                "工程根目录已重新绑定，旧扫描结果已清除，请重新扫描。"
            )
        self.refresh_projects()
        if (
            origin_still_active
            and self._current_view == "project"
            and self._controller is not None
            and self._controller.active_repo_id == repo_id
        ):
            self._project_page.set_project(project)
            self._footer_label.setText(
                f"{project.name} · 目录已重新绑定 · 当前版本 V{project.version_number}"
            )

    def open_verify_dialog(
        self, _repo_id: str | None = None
    ) -> VerifyRepositoryDialog | None:
        """Open the read-only repository integrity check dialog."""
        if self.is_unavailable or self._controller is None:
            return None
        project = self._project_page.project
        if project is None:
            return None
        if self._verify_dialog is not None and self._verify_dialog.isVisible():
            self._verify_dialog.raise_()
            self._verify_dialog.activateWindow()
            return self._verify_dialog
        dialog = VerifyRepositoryDialog(
            self._controller, project.repo_id, project.name, parent=self
        )
        dialog.finished.connect(
            lambda _res, dlg=dialog: self._on_verify_dialog_closed(dlg)
        )
        self._verify_dialog = dialog
        dialog.show()
        return dialog

    def _on_verify_dialog_closed(self, dialog: VerifyRepositoryDialog) -> None:
        if self._verify_dialog is dialog:
            self._verify_dialog = None
        self._closing_verify_dialogs.discard(dialog)

    def _on_commit_succeeded(
        self,
        _task_id: int,
        repo_id: str,
        commit: CommitRecord,
        origin_still_active: bool,
    ) -> None:
        self.refresh_projects()
        if (
            origin_still_active
            and self._current_view == "project"
            and self._controller is not None
            and self._controller.active_repo_id == repo_id
            and not self._controller.is_closing
        ):
            self._pending_commit_notice = f"V{commit.version_number} 已提交"
            self._pending_commit_project_ok = False
            self._pending_commit_history_ok = False
            self._pending_commit_refresh_error = None
            self._footer_label.setText(self._pending_commit_notice)
            self._controller.refresh_active_project(repo_id)

    def _on_repo_busy_changed(self, repo_id: str, is_busy: bool) -> None:
        if self._controller.active_repo_id == repo_id:
            self._project_page.set_repo_busy(is_busy)

    def begin_shutdown(self) -> None:
        if self._register_dialog is not None:
            self._register_dialog.trigger_cancel()
        if self._scan_dialog is not None:
            self._scan_dialog.trigger_cancel()
        for old_dialog in list(self._closing_scan_dialogs):
            old_dialog.cancel_and_close()
        self._dismiss_snapshot_dialog()
        self._dismiss_compare_dialog()
        self._dismiss_export_dialog()
        for old_export in list(self._closing_export_dialogs):
            old_export.cancel_and_close()
        self._dismiss_rebind_dialog()
        for old_rebind in list(self._closing_rebind_dialogs):
            old_rebind.cancel_and_close()
        self._dismiss_verify_dialog()
        for old_verify in list(self._closing_verify_dialogs):
            old_verify.cancel_and_close()

        preview = self._project_page.preview_panel
        self._preview_shutdown_done = preview.is_shutdown
        if not self._preview_shutdown_done:
            preview.begin_shutdown()

        if self._controller is None:
            self._controller_shutdown_done = True
            self._unattached_shutdown_emitted = True
            self._maybe_emit_shutdown_finished()
            return

        self._controller_shutdown_done = self._controller.is_shutdown
        if not self._controller_shutdown_done:
            self._controller.begin_shutdown()
        self._maybe_emit_shutdown_finished()

    def _on_controller_shutdown_finished(self) -> None:
        self._controller_shutdown_done = True
        self._maybe_emit_shutdown_finished()

    def _on_preview_shutdown_finished(self) -> None:
        self._preview_shutdown_done = True
        self._maybe_emit_shutdown_finished()

    def _maybe_emit_shutdown_finished(self) -> None:
        if (
            self._controller_shutdown_done
            and self._preview_shutdown_done
            and not self._shutdown_emitted
        ):
            self._shutdown_emitted = True
            QTimer.singleShot(0, self.shutdown_finished.emit)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.ensure_loaded()

    # ------------------------------------------------------------ Controller slots

    def _on_projects_loading(self) -> None:
        self._project_list_page.show_loading()
        if self._current_view == "list":
            self._footer_label.setText("正在加载工程列表...")

    def _on_projects_loaded(self, projects: list[ProjectRecord]) -> None:
        self._projects_count = len(projects)
        self._project_list_page.set_projects(projects)
        if self._current_view == "list":
            self._footer_label.setText(f"{self._projects_count} 个工程")

    def _on_projects_failed(self, message: str) -> None:
        self._project_list_page.show_error(message)
        if self._current_view == "list":
            self._footer_label.setText(f"加载失败：{message}")

    def _on_project_loading(self, repo_id: str) -> None:
        self._project_page.show_loading(repo_id)
        if self._current_view == "project":
            self._footer_label.setText("正在加载工程详情与提交历史...")

    @property
    def footer_text(self) -> str:
        return self._footer_label.text()

    def _on_project_loaded(self, project: ProjectRecord) -> None:
        self._project_page.set_project(project)
        self._project_crumb.setText(f"› {project.name}")
        status_note = "" if project.workspace_status == "AVAILABLE" else " · 工程目录不可用"
        if self._pending_commit_notice:
            self._pending_commit_project_ok = True
            if self._pending_commit_refresh_error is not None:
                self._footer_label.setText(
                    f"{self._pending_commit_notice} · {self._pending_commit_refresh_error}"
                )
            else:
                self._footer_label.setText(
                    f"{self._pending_commit_notice} · {project.name} · 当前版本 V{project.version_number}{status_note}"
                )
                if self._pending_commit_history_ok:
                    self._pending_commit_notice = None
        else:
            self._footer_label.setText(
                f"{project.name} · 当前版本 V{project.version_number}{status_note}"
            )

    def _on_project_failed(self, _repo_id: str, message: str) -> None:
        self._project_page.show_project_error(message)
        if self._pending_commit_notice:
            self._pending_commit_refresh_error = f"刷新失败：{message}"
            self._footer_label.setText(
                f"{self._pending_commit_notice} · {self._pending_commit_refresh_error}"
            )
        else:
            self._footer_label.setText(f"工程加载失败：{message}")

    def _on_history_loaded(self, repo_id: str, commits: list[CommitRecord]) -> None:
        self._project_page.set_history(repo_id, commits)
        if self._pending_commit_notice:
            self._pending_commit_history_ok = True
            if (
                self._pending_commit_project_ok
                and self._pending_commit_refresh_error is None
                and self._project_page.project is not None
            ):
                project = self._project_page.project
                status_note = (
                    "" if project.workspace_status == "AVAILABLE" else " · 工程目录不可用"
                )
                self._footer_label.setText(
                    f"{self._pending_commit_notice} · {project.name} · 当前版本 V{project.version_number}{status_note}"
                )
                self._pending_commit_notice = None

    def _on_history_failed(self, _repo_id: str, message: str) -> None:
        self._project_page.show_history_error(message)
        if self._pending_commit_notice:
            self._pending_commit_refresh_error = f"历史刷新失败：{message}"
            self._footer_label.setText(
                f"{self._pending_commit_notice} · {self._pending_commit_refresh_error}"
            )

    def _on_commit_expand_requested(self, repo_id: str, commit_id: str) -> None:
        self._controller.load_commit_detail(repo_id, commit_id, force=False)

    def _on_commit_retry_requested(self, repo_id: str, commit_id: str) -> None:
        self._controller.load_commit_detail(repo_id, commit_id, force=True)

    def _on_commit_detail_loading(self, _repo_id: str, commit_id: str) -> None:
        self._project_page.set_commit_loading(commit_id)

    def _on_commit_detail_loaded(
        self, _repo_id: str, commit_id: str, detail: CommitDetail
    ) -> None:
        self._project_page.set_commit_detail(commit_id, detail)

    def _on_commit_detail_failed(
        self, _repo_id: str, commit_id: str, message: str
    ) -> None:
        self._project_page.set_commit_error(commit_id, message)
