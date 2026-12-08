"""Dialog for registering a new CAD project and creating its initial V1 commit."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import CommitRecord, FileType, TaskProgress
from cad_library.ui.version_control.controller import (
    VersionControlController,
    format_progress_text,
    map_progress_to_bar,
)

RegisterDialogState = Literal["loading_types", "ready", "registering", "cancelling"]


class RegisterProjectDialog(QDialog):
    """Non-blocking dialog for P6.2 project registration.

    Unifies the Cancel button, window ``X`` close button, and ``Esc`` key onto
    a single cooperative cancellation path when a registration task is running.
    Preserves all form inputs if registration fails or is cancelled.
    """

    registration_completed = pyqtSignal(object, bool)  # (CommitRecord, origin_still_active)

    def __init__(
        self,
        controller: VersionControlController,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建工程")
        self.setMinimumWidth(480)

        self._controller = controller
        self._directory_picker = directory_picker or self._default_directory_picker
        self._state: RegisterDialogState = "loading_types"
        self._active_task_id: int | None = None
        self._cancelling: bool = False
        self._type_checkboxes: dict[str, QCheckBox] = {}
        self._file_types: tuple[FileType, ...] = ()

        self._build_ui()
        self._connect_controller()

        cached = self._controller.get_cached_file_types()
        if cached is not None:
            self._populate_file_types(cached)
        else:
            self._set_loading_types_state()
            self._controller.load_file_types()

    @staticmethod
    def _default_directory_picker(parent: QWidget, caption: str) -> str:
        return QFileDialog.getExistingDirectory(parent, caption, "")

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(8)

        self._name_edit = QLineEdit(self)
        self._name_edit.setPlaceholderText("例如：发动机装配")
        form.addRow("工程名称 *:", self._name_edit)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self._path_edit = QLineEdit(self)
        self._path_edit.setPlaceholderText("请选择本地工程根目录")
        dir_row.addWidget(self._path_edit, stretch=1)

        self._browse_btn = QPushButton("浏览...", self)
        self._browse_btn.clicked.connect(self._on_browse_clicked)
        dir_row.addWidget(self._browse_btn)
        form.addRow("工程目录 *:", dir_row)

        self._types_container = QWidget(self)
        self._types_layout = QVBoxLayout(self._types_container)
        self._types_layout.setContentsMargins(0, 0, 0, 0)
        self._types_layout.setSpacing(4)
        self._types_placeholder = QLabel("正在加载文件类型预设...", self._types_container)
        self._types_layout.addWidget(self._types_placeholder)
        form.addRow("受管文件类型 *:", self._types_container)

        layout.addLayout(form)

        self._progress_panel = QWidget(self)
        prog_layout = QVBoxLayout(self._progress_panel)
        prog_layout.setContentsMargins(0, 4, 0, 4)
        prog_layout.setSpacing(4)
        self._progress_label = QLabel("", self._progress_panel)
        prog_layout.addWidget(self._progress_label)
        self._progress_bar = QProgressBar(self._progress_panel)
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setTextVisible(False)
        prog_layout.addWidget(self._progress_bar)
        self._progress_panel.hide()
        layout.addWidget(self._progress_panel)

        self._error_label = QLabel("", self)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        layout.addWidget(self._error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.clicked.connect(self._handle_cancel_or_close)
        btn_row.addWidget(self._cancel_btn)

        self._submit_btn = QPushButton("注册工程", self)
        self._submit_btn.setObjectName("P6PrimaryButton")
        self._submit_btn.setDefault(True)
        self._submit_btn.clicked.connect(self._on_submit_clicked)
        btn_row.addWidget(self._submit_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.file_types_loaded.connect(self._on_file_types_loaded)
        self._controller.file_types_failed.connect(self._on_file_types_failed)
        self._controller.register_progress.connect(self._on_register_progress)
        self._controller.register_succeeded.connect(self._on_register_succeeded)
        self._controller.register_failed.connect(self._on_register_failed)
        self._controller.register_cancelled.connect(self._on_register_cancelled)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.file_types_loaded, self._on_file_types_loaded),
            (self._controller.file_types_failed, self._on_file_types_failed),
            (self._controller.register_progress, self._on_register_progress),
            (self._controller.register_succeeded, self._on_register_succeeded),
            (self._controller.register_failed, self._on_register_failed),
            (self._controller.register_cancelled, self._on_register_cancelled),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    @property
    def state(self) -> RegisterDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def error_text(self) -> str:
        return self._error_label.text()

    @property
    def progress_text(self) -> str:
        return self._progress_label.text()

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    def set_project_name(self, name: str) -> None:
        self._name_edit.setText(name)

    def project_name(self) -> str:
        return self._name_edit.text()

    def set_root_path(self, path_text: str) -> None:
        self._path_edit.setText(path_text)

    def root_path_text(self) -> str:
        return self._path_edit.text()

    def available_file_type_ids(self) -> list[str]:
        return list(self._type_checkboxes.keys())

    def selected_file_type_ids(self) -> list[str]:
        return [
            ft_id for ft_id, cb in self._type_checkboxes.items() if cb.isChecked()
        ]

    def set_file_type_checked(self, file_type_id: str, checked: bool) -> None:
        cb = self._type_checkboxes.get(file_type_id)
        if cb is not None:
            cb.setChecked(checked)

    def trigger_browse(self) -> None:
        self._on_browse_clicked()

    def trigger_submit(self) -> None:
        self._on_submit_clicked()

    def trigger_cancel(self) -> None:
        self._handle_cancel_or_close()

    def _set_loading_types_state(self) -> None:
        self._state = "loading_types"
        self._submit_btn.setEnabled(False)
        self._types_placeholder.setText("正在加载文件类型预设...")
        self._types_placeholder.show()

    def _populate_file_types(self, file_types: tuple[FileType, ...]) -> None:
        self._file_types = file_types
        self._types_placeholder.hide()
        for cb in self._type_checkboxes.values():
            cb.deleteLater()
        self._type_checkboxes.clear()

        for ft in file_types:
            cb = QCheckBox(ft.label, self._types_container)
            cb.setChecked(ft.enabled_by_default)
            self._types_layout.addWidget(cb)
            self._type_checkboxes[ft.id] = cb

        self._state = "ready"
        self._submit_btn.setEnabled(True)

    def _set_form_enabled(self, enabled: bool) -> None:
        self._name_edit.setEnabled(enabled)
        self._path_edit.setEnabled(enabled)
        self._browse_btn.setEnabled(enabled)
        for cb in self._type_checkboxes.values():
            cb.setEnabled(enabled)
        self._submit_btn.setEnabled(enabled)

    def _show_error(self, message: str) -> None:
        self._error_label.setText(message)
        self._error_label.show()

    def _clear_error(self) -> None:
        self._error_label.setText("")
        self._error_label.hide()

    def _on_browse_clicked(self) -> None:
        if self._active_task_id is not None:
            return
        selected = self._directory_picker(self, "选择 CAD 工程根目录")
        if selected:
            self._path_edit.setText(selected)
            if not self._name_edit.text().strip():
                self._name_edit.setText(Path(selected).name)

    def _on_submit_clicked(self) -> None:
        if self._state != "ready" or self._active_task_id is not None:
            return

        name = self._name_edit.text().strip()
        if not name:
            self._show_error("请输入工程名称。")
            return

        raw_path = self._path_edit.text().strip()
        if not raw_path:
            self._show_error("请选择工程根目录。")
            return

        root_path = Path(raw_path)
        if not root_path.is_absolute():
            self._show_error("工程根目录必须是绝对路径。")
            return

        selected_types = self.selected_file_type_ids()
        if not selected_types:
            self._show_error("请至少选择一种受管文件类型。")
            return

        self._clear_error()
        self._state = "registering"
        self._cancelling = False
        self._set_form_enabled(False)
        self._cancel_btn.setEnabled(True)
        self._cancel_btn.setText("取消注册")
        self._progress_label.setText("正在启动工程注册...")
        self._progress_bar.setRange(0, 0)
        self._progress_panel.show()

        task_id = self._controller.register_project(name, root_path, selected_types)
        if task_id is None:
            self._restore_ready_state("无法启动工程注册任务，请稍后重试。")
            return
        self._active_task_id = task_id

    def _handle_cancel_or_close(self) -> None:
        if self._active_task_id is None:
            self._disconnect_controller()
            super().reject()
            return
        self._request_cancel()

    def _request_cancel(self) -> None:
        if self._active_task_id is None or self._cancelling:
            return
        self._cancelling = True
        self._state = "cancelling"
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.setText("正在取消...")
        self._progress_label.setText("正在请求取消...")
        self._controller.cancel_task(self._active_task_id)

    def reject(self) -> None:
        """Intercept Esc key so it routes through the unified cancel command."""
        self._handle_cancel_or_close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Intercept top-right X button so busy tasks are cancelled cooperatively."""
        if self._active_task_id is not None:
            event.ignore()
            self._request_cancel()
            return
        self._disconnect_controller()
        super().closeEvent(event)

    def _restore_ready_state(self, error_message: str | None = None) -> None:
        self._active_task_id = None
        self._cancelling = False
        self._state = "ready"
        self._progress_panel.hide()
        self._set_form_enabled(True)
        self._cancel_btn.setEnabled(True)
        self._cancel_btn.setText("取消")
        if error_message:
            self._show_error(error_message)

    def _on_file_types_loaded(self, file_types: tuple[FileType, ...]) -> None:
        if self._state == "loading_types":
            self._populate_file_types(file_types)

    def _on_file_types_failed(self, message: str) -> None:
        if self._state == "loading_types":
            self._types_placeholder.setText(f"加载文件类型失败：{message}")
            self._show_error(f"加载文件类型预设失败：{message}")

    def _on_register_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id:
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_register_succeeded(
        self, task_id: int, commit: CommitRecord, origin_still_active: bool
    ) -> None:
        if task_id != self._active_task_id:
            return
        self._active_task_id = None
        self._cancelling = False
        self._disconnect_controller()
        self.registration_completed.emit(commit, origin_still_active)
        super().accept()

    def _on_register_failed(self, task_id: int, _code: str, message: str) -> None:
        if task_id != self._active_task_id:
            return
        self._restore_ready_state(message)

    def _on_register_cancelled(self, task_id: int) -> None:
        if task_id != self._active_task_id:
            return
        self._restore_ready_state("工程注册已取消。")
