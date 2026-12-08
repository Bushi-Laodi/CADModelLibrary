"""Dialog for configuring tracked CAD file types for a registered project."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import FileType, ProjectRecord
from cad_library.ui.version_control.controller import VersionControlController

FileTypesDialogState = Literal["loading", "ready", "saving"]


class FileTypesDialog(QDialog):
    """Dialog for editing a project's tracked file type presets.

    Skips backend submission when the selected type set is identical to the
    project's current configuration.
    """

    def __init__(
        self,
        controller: VersionControlController,
        project: ProjectRecord,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"文件类型配置 · {project.name}")
        self.setMinimumWidth(400)

        self._controller = controller
        self._repo_id = project.repo_id
        self._initial_ids: frozenset[str] = frozenset(project.file_type_ids)
        self._state: FileTypesDialogState = "loading"
        self._checkboxes: dict[str, QCheckBox] = {}

        self._build_ui()
        self._connect_controller()

        cached = self._controller.get_cached_file_types()
        if cached is not None:
            self._populate_types(cached)
        else:
            self._controller.load_file_types()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        desc = QLabel(
            "选择该工程受管理的 CAD 文件类型。停用类型不会删除工作区文件或历史快照，但会清除旧扫描结果。",
            self,
        )
        desc.setWordWrap(True)
        desc.setObjectName("P6Subtitle")
        layout.addWidget(desc)

        self._types_container = QWidget(self)
        self._types_layout = QVBoxLayout(self._types_container)
        self._types_layout.setContentsMargins(0, 4, 0, 4)
        self._types_layout.setSpacing(6)
        self._placeholder = QLabel("正在加载文件类型预设...", self._types_container)
        self._types_layout.addWidget(self._placeholder)
        layout.addWidget(self._types_container)

        self._status_label = QLabel("", self)
        self._status_label.setObjectName("P6Subtitle")
        self._status_label.hide()
        layout.addWidget(self._status_label)

        self._error_label = QLabel("", self)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        layout.addWidget(self._error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._cancel_btn)

        self._save_btn = QPushButton("保存配置", self)
        self._save_btn.setObjectName("P6PrimaryButton")
        self._save_btn.setEnabled(False)
        self._save_btn.setDefault(True)
        self._save_btn.clicked.connect(self._on_save_clicked)
        btn_row.addWidget(self._save_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.file_types_loaded.connect(self._on_file_types_loaded)
        self._controller.file_types_failed.connect(self._on_file_types_failed)
        self._controller.file_types_updated.connect(self._on_file_types_updated)
        self._controller.file_types_update_failed.connect(self._on_file_types_update_failed)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.file_types_loaded, self._on_file_types_loaded),
            (self._controller.file_types_failed, self._on_file_types_failed),
            (self._controller.file_types_updated, self._on_file_types_updated),
            (self._controller.file_types_update_failed, self._on_file_types_update_failed),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    @property
    def state(self) -> FileTypesDialogState:
        return self._state

    @property
    def error_text(self) -> str:
        return self._error_label.text()

    def available_file_type_ids(self) -> list[str]:
        return list(self._checkboxes.keys())

    def selected_file_type_ids(self) -> list[str]:
        return [ft_id for ft_id, cb in self._checkboxes.items() if cb.isChecked()]

    def set_file_type_checked(self, file_type_id: str, checked: bool) -> None:
        cb = self._checkboxes.get(file_type_id)
        if cb is not None:
            cb.setChecked(checked)

    def trigger_save(self) -> None:
        self._on_save_clicked()

    def _populate_types(self, file_types: tuple[FileType, ...]) -> None:
        self._placeholder.hide()
        for cb in self._checkboxes.values():
            cb.deleteLater()
        self._checkboxes.clear()

        for ft in file_types:
            cb = QCheckBox(ft.label, self._types_container)
            cb.setChecked(ft.id in self._initial_ids)
            self._types_layout.addWidget(cb)
            self._checkboxes[ft.id] = cb

        self._state = "ready"
        self._save_btn.setEnabled(True)

    def _set_controls_enabled(self, enabled: bool) -> None:
        for cb in self._checkboxes.values():
            cb.setEnabled(enabled)
        self._save_btn.setEnabled(enabled)
        self._cancel_btn.setEnabled(enabled)

    def _on_save_clicked(self) -> None:
        if self._state != "ready":
            return

        selected = self.selected_file_type_ids()
        if not selected:
            self._error_label.setText("请至少保留一种受管文件类型。")
            self._error_label.show()
            return

        # Identical configuration must not send a redundant backend request.
        if frozenset(selected) == self._initial_ids:
            self._disconnect_controller()
            super().accept()
            return

        self._error_label.hide()
        self._state = "saving"
        self._set_controls_enabled(False)
        self._status_label.setText("正在保存文件类型配置...")
        self._status_label.show()

        submitted = self._controller.update_file_types(self._repo_id, selected)
        if submitted is None:
            self._restore_ready("当前工程正在执行其他操作，请稍后重试。")

    def _restore_ready(self, error_message: str | None = None) -> None:
        self._state = "ready"
        self._status_label.hide()
        self._set_controls_enabled(True)
        if error_message:
            self._error_label.setText(error_message)
            self._error_label.show()

    def reject(self) -> None:
        if self._state == "saving":
            return
        self._disconnect_controller()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._state == "saving":
            event.ignore()
            return
        self._disconnect_controller()
        super().closeEvent(event)

    def _on_file_types_loaded(self, file_types: tuple[FileType, ...]) -> None:
        if self._state == "loading":
            self._populate_types(file_types)

    def _on_file_types_failed(self, message: str) -> None:
        if self._state == "loading":
            self._placeholder.setText(f"加载失败：{message}")
            self._error_label.setText(f"加载文件类型预设失败：{message}")
            self._error_label.show()

    def _on_file_types_updated(
        self, repo_id: str, _project: ProjectRecord, _config_gen: int
    ) -> None:
        if repo_id != self._repo_id or self._state != "saving":
            return
        self._state = "ready"
        self._disconnect_controller()
        super().accept()

    def _on_file_types_update_failed(self, repo_id: str, message: str) -> None:
        if repo_id != self._repo_id or self._state != "saving":
            return
        self._restore_ready(message)
