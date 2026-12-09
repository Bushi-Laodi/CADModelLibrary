"""Modal dialog for exporting a complete historical commit to a new directory."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import ExportResult, TaskProgress
from cad_library.ui.version_control.controller import (
    VersionControlController,
    format_progress_text,
    map_progress_to_bar,
)
from cad_library.ui.version_control.dialogs.snapshot_dialog import _format_size

ExportDialogState = Literal["form", "exporting", "cancelling", "success"]

_INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_default_folder_name(project_name: str, version_number: int) -> str:
    cleaned = _INVALID_NAME_RE.sub("_", project_name).strip().rstrip(".")
    base = cleaned or "CADExport"
    return f"{base}-V{version_number}"


def _validate_folder_name(name: str) -> str | None:
    stripped = name.strip()
    if not stripped:
        return "请输入新目录名称。"
    if stripped in (".", "..") or "/" in stripped or "\\" in stripped:
        return "新目录名称不能包含路径分隔符或相对路径。"
    if _INVALID_NAME_RE.search(stripped) is not None:
        return "新目录名称包含不支持的字符。"
    if stripped.endswith((".", " ")):
        return "新目录名称不能以点号或空格结尾。"
    return None


class ExportVersionDialog(QDialog):
    """Collect parent directory + new folder name and run ``export_version``."""

    def __init__(
        self,
        controller: VersionControlController,
        repo_id: str,
        project_name: str,
        commit_id: str,
        version_number: int,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"导出历史版本 · V{version_number}")
        self.setMinimumSize(540, 320)

        self._controller = controller
        self._repo_id = repo_id
        self._project_name = project_name
        self._commit_id = commit_id
        self._version_number = version_number
        self._directory_picker = directory_picker

        self._state: ExportDialogState = "form"
        self._active_task_id: int | None = None
        self._cancelling: bool = False
        self._close_after_settle: bool = False
        self._last_result: ExportResult | None = None
        self._last_error_code: str = ""
        self._last_error_message: str = ""

        self._build_ui()
        self._connect_controller()
        self._update_preview_and_button()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self._stack = QStackedWidget(self)

        # Page 0: Target directory form
        form_page = QWidget(self._stack)
        form_outer = QVBoxLayout(form_page)
        form_outer.setContentsMargins(0, 0, 0, 0)
        form_outer.setSpacing(10)

        intro = QLabel(
            f"将 {self._project_name} 的 V{self._version_number} 完整快照导出到新目录（不会修改原工程目录）。",
            form_page,
        )
        intro.setObjectName("P6Subtitle")
        intro.setWordWrap(True)
        form_outer.addWidget(intro)

        form = QFormLayout()
        form.setSpacing(10)

        parent_row = QHBoxLayout()
        parent_row.setSpacing(8)
        self._parent_dir_edit = QLineEdit(form_page)
        self._parent_dir_edit.setPlaceholderText("请选择已有上级目录...")
        self._parent_dir_edit.textChanged.connect(self._update_preview_and_button)
        parent_row.addWidget(self._parent_dir_edit, stretch=1)

        self._browse_btn = QPushButton("选择目录...", form_page)
        self._browse_btn.setObjectName("P6NavButton")
        self._browse_btn.clicked.connect(self._on_browse_clicked)
        parent_row.addWidget(self._browse_btn)
        form.addRow("上级目录：", parent_row)

        self._folder_name_edit = QLineEdit(form_page)
        self._folder_name_edit.setText(
            _sanitize_default_folder_name(self._project_name, self._version_number)
        )
        self._folder_name_edit.setPlaceholderText(f"例如：{self._project_name}-V{self._version_number}")
        self._folder_name_edit.textChanged.connect(self._update_preview_and_button)
        form.addRow("新目录名：", self._folder_name_edit)

        self._target_preview_label = QLabel("", form_page)
        self._target_preview_label.setObjectName("P6CardMeta")
        self._target_preview_label.setWordWrap(True)
        form.addRow("导出目标：", self._target_preview_label)

        form_outer.addLayout(form)

        self._feedback_label = QLabel("", form_page)
        self._feedback_label.setObjectName("P6ErrorText")
        self._feedback_label.setWordWrap(True)
        self._feedback_label.hide()
        form_outer.addWidget(self._feedback_label)
        form_outer.addStretch(1)

        self._stack.addWidget(form_page)

        # Page 1: Exporting / Cancelling progress
        prog_page = QWidget(self._stack)
        prog_layout = QVBoxLayout(prog_page)
        prog_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.setSpacing(10)

        self._progress_label = QLabel("正在准备导出...", prog_page)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.addWidget(self._progress_label)

        self._progress_bar = QProgressBar(prog_page)
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setMinimumWidth(360)
        self._progress_bar.setTextVisible(False)
        prog_layout.addWidget(self._progress_bar)

        self._stack.addWidget(prog_page)

        # Page 2: Export succeeded summary
        success_page = QWidget(self._stack)
        succ_layout = QVBoxLayout(success_page)
        succ_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        succ_layout.setSpacing(10)

        succ_title = QLabel(f"V{self._version_number} 导出完成", success_page)
        succ_title.setStyleSheet("font-size: 16px; font-weight: 700; color: #145937;")
        succ_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        succ_layout.addWidget(succ_title)

        summary_card = QFrame(success_page)
        summary_card.setObjectName("P6SummaryBar")
        card_layout = QVBoxLayout(summary_card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(6)

        self._result_dir_label = QLabel("", summary_card)
        self._result_dir_label.setWordWrap(True)
        card_layout.addWidget(self._result_dir_label)

        self._result_stats_label = QLabel("", summary_card)
        self._result_stats_label.setObjectName("P6Subtitle")
        card_layout.addWidget(self._result_stats_label)

        succ_layout.addWidget(summary_card)
        self._stack.addWidget(success_page)

        layout.addWidget(self._stack, stretch=1)

        # Footer buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._export_btn = QPushButton("开始导出", self)
        self._export_btn.setObjectName("P6PrimaryButton")
        self._export_btn.clicked.connect(self.start_export)
        btn_row.addWidget(self._export_btn)

        self._cancel_or_close_btn = QPushButton("关闭", self)
        self._cancel_or_close_btn.setObjectName("P6NavButton")
        self._cancel_or_close_btn.clicked.connect(self._handle_cancel_or_close)
        btn_row.addWidget(self._cancel_or_close_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.export_progress.connect(self._on_export_progress)
        self._controller.export_succeeded.connect(self._on_export_succeeded)
        self._controller.export_failed.connect(self._on_export_failed)
        self._controller.export_cancelled.connect(self._on_export_cancelled)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.export_progress, self._on_export_progress),
            (self._controller.export_succeeded, self._on_export_succeeded),
            (self._controller.export_failed, self._on_export_failed),
            (self._controller.export_cancelled, self._on_export_cancelled),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    # ------------------------------------------------------------ Public properties & API

    @property
    def repo_id(self) -> str:
        return self._repo_id

    @property
    def commit_id(self) -> str:
        return self._commit_id

    @property
    def state(self) -> ExportDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def parent_dir(self) -> str:
        return self._parent_dir_edit.text().strip()

    @property
    def folder_name(self) -> str:
        return self._folder_name_edit.text().strip()

    @property
    def target_dir(self) -> Path | None:
        parent_txt = self.parent_dir
        name_txt = self.folder_name
        if not parent_txt or _validate_folder_name(name_txt) is not None:
            return None
        return Path(parent_txt) / name_txt

    @property
    def is_export_enabled(self) -> bool:
        return self._export_btn.isEnabled()

    @property
    def feedback_text(self) -> str:
        return self._feedback_label.text()

    @property
    def last_error_code(self) -> str:
        return self._last_error_code

    @property
    def last_result(self) -> ExportResult | None:
        return self._last_result

    @property
    def result_summary_text(self) -> str:
        return f"{self._result_dir_label.text()}\n{self._result_stats_label.text()}"

    def set_parent_dir(self, path: str | Path) -> None:
        self._parent_dir_edit.setText(str(path))

    def set_folder_name(self, name: str) -> None:
        self._folder_name_edit.setText(name)

    def trigger_export(self) -> None:
        self.start_export()

    def trigger_cancel(self) -> None:
        self._handle_cancel_or_close()

    def cancel_and_close(self) -> None:
        self._close_after_settle = True
        if self._active_task_id is None:
            self._disconnect_controller()
            super().reject()
            return
        self._request_cancel()

    # ------------------------------------------------------------ Form & actions

    def _on_browse_clicked(self) -> None:
        if self._active_task_id is not None:
            return
        if self._directory_picker is not None:
            chosen = self._directory_picker(self, "选择导出上级目录")
        else:
            chosen = QFileDialog.getExistingDirectory(
                self, "选择导出上级目录", self.parent_dir
            )
        if chosen:
            self._parent_dir_edit.setText(chosen)

    def _update_preview_and_button(self) -> None:
        parent_txt = self.parent_dir
        name_txt = self.folder_name
        name_err = _validate_folder_name(name_txt) if name_txt else "请输入新目录名称。"

        if parent_txt and name_err is None:
            full = Path(parent_txt) / name_txt
            self._target_preview_label.setText(str(full))
            can_start = self._state == "form" and self._active_task_id is None
        else:
            self._target_preview_label.setText("请先选择上级目录并填写有效的新目录名")
            can_start = False

        self._export_btn.setEnabled(can_start)

    def start_export(self) -> None:
        if self._active_task_id is not None or self._state != "form":
            return

        parent_txt = self.parent_dir
        if not parent_txt:
            self._show_form_feedback("请选择已有的上级目录。")
            return
        parent_path = Path(parent_txt)
        if not parent_path.is_absolute():
            self._show_form_feedback("上级目录必须是绝对路径。")
            return

        name_err = _validate_folder_name(self.folder_name)
        if name_err is not None:
            self._show_form_feedback(name_err)
            return

        target_dir = parent_path / self.folder_name
        self._feedback_label.hide()
        self._last_error_code = ""
        self._last_error_message = ""
        self._last_result = None
        self._state = "exporting"
        self._cancelling = False

        self._progress_label.setText("正在启动历史版本导出...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(1)
        self._export_btn.hide()
        self._cancel_or_close_btn.setText("取消导出")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.export_version(
            self._repo_id, self._commit_id, target_dir
        )
        if task_id is None:
            self._return_to_form("无法启动导出任务，请稍后重试。")
            return
        self._active_task_id = task_id

    def _show_form_feedback(self, message: str) -> None:
        self._feedback_label.setText(message)
        self._feedback_label.show()

    def _return_to_form(self, message: str) -> None:
        self._active_task_id = None
        self._cancelling = False
        self._state = "form"
        self._stack.setCurrentIndex(0)
        self._export_btn.show()
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)
        self._show_form_feedback(message)
        self._update_preview_and_button()

    # ------------------------------------------------------------ Cancel & close

    def _handle_cancel_or_close(self) -> None:
        if self._active_task_id is None:
            self._disconnect_controller()
            if self._state == "success":
                super().accept()
            else:
                super().reject()
            return
        self._request_cancel()

    def _request_cancel(self) -> None:
        if self._active_task_id is None or self._cancelling:
            return
        self._cancelling = True
        self._state = "cancelling"
        self._cancel_or_close_btn.setEnabled(False)
        self._cancel_or_close_btn.setText("正在取消...")
        self._progress_label.setText("正在请求取消...")
        self._controller.cancel_task(self._active_task_id)

    def reject(self) -> None:
        self._handle_cancel_or_close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._active_task_id is not None:
            event.ignore()
            self._request_cancel()
            return
        self._disconnect_controller()
        super().closeEvent(event)

    # ------------------------------------------------------------ Controller slots

    def _on_export_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id:
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_export_succeeded(
        self,
        task_id: int,
        repo_id: str,
        commit_id: str,
        result: ExportResult,
    ) -> None:
        if (
            task_id != self._active_task_id
            or repo_id != self._repo_id
            or commit_id != self._commit_id
        ):
            return
        self._active_task_id = None
        self._cancelling = False
        self._last_result = result
        if self._close_after_settle:
            self._disconnect_controller()
            super().accept()
            return

        self._state = "success"
        self._result_dir_label.setText(f"导出目录：{result.target_dir}")
        if result.file_count == 0:
            self._result_stats_label.setText("共 0 个文件（已创建空目录） · 0 B")
        else:
            self._result_stats_label.setText(
                f"共 {result.file_count} 个文件 · {_format_size(result.bytes_written)}"
            )
        self._stack.setCurrentIndex(2)
        self._export_btn.hide()
        self._cancel_or_close_btn.setText("完成")
        self._cancel_or_close_btn.setEnabled(True)

    def _on_export_failed(
        self,
        task_id: int,
        repo_id: str,
        commit_id: str,
        code: str,
        message: str,
    ) -> None:
        if (
            task_id != self._active_task_id
            or repo_id != self._repo_id
            or commit_id != self._commit_id
        ):
            return
        self._last_error_code = code
        self._last_error_message = message
        if self._close_after_settle:
            self._active_task_id = None
            self._cancelling = False
            self._disconnect_controller()
            super().reject()
            return
        # Preserve parent_dir and folder_name so user can rename on conflict and retry.
        self._return_to_form(message)

    def _on_export_cancelled(
        self, task_id: int, repo_id: str, commit_id: str
    ) -> None:
        if (
            task_id != self._active_task_id
            or repo_id != self._repo_id
            or commit_id != self._commit_id
        ):
            return
        if self._close_after_settle:
            self._active_task_id = None
            self._cancelling = False
            self._disconnect_controller()
            super().reject()
            return
        self._return_to_form("导出已取消。")
