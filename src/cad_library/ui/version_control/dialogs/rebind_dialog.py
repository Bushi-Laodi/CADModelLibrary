"""Modal dialog for previewing and confirming project root directory rebinding."""

from __future__ import annotations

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
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import (
    ChangePreview,
    ChangeStatus,
    FileChange,
    ProjectRecord,
    TaskProgress,
)
from cad_library.ui.version_control.controller import (
    VersionControlController,
    format_progress_text,
    map_progress_to_bar,
)
from cad_library.ui.version_control.dialogs.scan_dialog import _insert_posix_tree

RebindDialogState = Literal[
    "select", "previewing", "preview", "confirming", "cancelling"
]

_GROUP_META: tuple[tuple[ChangeStatus, str, bool], ...] = (
    ("ADDED", "新增", True),
    ("MODIFIED", "修改", True),
    ("DELETED", "删除", True),
    ("UNCHANGED", "未变化", False),
)


class RebindProjectDialog(QDialog):
    """Select candidate directory, inspect diff against HEAD, and confirm rebind."""

    def __init__(
        self,
        controller: VersionControlController,
        project: ProjectRecord,
        *,
        directory_picker: Callable[[QWidget, str], str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"重新绑定工程目录 · {project.name}")
        self.setMinimumSize(660, 480)

        self._controller = controller
        self._project = project
        self._repo_id = project.repo_id
        self._directory_picker = directory_picker

        self._state: RebindDialogState = "select"
        self._active_task_id: int | None = None
        self._active_task_kind: Literal["preview", "confirm"] | None = None
        self._cancelling: bool = False
        self._close_after_settle: bool = False
        self._preview: ChangePreview | None = None
        self._last_error_code: str = ""
        self._last_error_message: str = ""
        self._confirmed_project: ProjectRecord | None = None

        self._build_ui()
        self._connect_controller()
        self._update_select_controls()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self._stack = QStackedWidget(self)

        # Page 0: Candidate directory selection
        select_page = QWidget(self._stack)
        sel_layout = QVBoxLayout(select_page)
        sel_layout.setContentsMargins(0, 0, 0, 0)
        sel_layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(10)

        cur_path_lbl = QLabel(str(self._project.root_path), select_page)
        cur_path_lbl.setObjectName("P6Subtitle")
        cur_path_lbl.setWordWrap(True)
        form.addRow("当前绑定目录：", cur_path_lbl)

        cand_row = QHBoxLayout()
        cand_row.setSpacing(8)
        self._candidate_edit = QLineEdit(select_page)
        self._candidate_edit.setPlaceholderText("请选择新的本地工程根目录...")
        self._candidate_edit.textChanged.connect(self._update_select_controls)
        cand_row.addWidget(self._candidate_edit, stretch=1)

        browse_btn = QPushButton("选择目录...", select_page)
        browse_btn.setObjectName("P6NavButton")
        browse_btn.clicked.connect(self._on_browse_clicked)
        cand_row.addWidget(browse_btn)
        form.addRow("候选目录：", cand_row)

        sel_layout.addLayout(form)

        self._select_feedback_label = QLabel("", select_page)
        self._select_feedback_label.setObjectName("P6ErrorText")
        self._select_feedback_label.setWordWrap(True)
        self._select_feedback_label.hide()
        sel_layout.addWidget(self._select_feedback_label)
        sel_layout.addStretch(1)
        self._stack.addWidget(select_page)

        # Page 1: Progress / Cancelling
        prog_page = QWidget(self._stack)
        prog_layout = QVBoxLayout(prog_page)
        prog_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.setSpacing(10)

        self._progress_label = QLabel("正在扫描候选目录...", prog_page)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.addWidget(self._progress_label)

        self._progress_bar = QProgressBar(prog_page)
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setMinimumWidth(360)
        self._progress_bar.setTextVisible(False)
        prog_layout.addWidget(self._progress_bar)
        self._stack.addWidget(prog_page)

        # Page 2: Preview & Confirm (zero diff is also confirmable)
        preview_page = QWidget(self._stack)
        prev_layout = QVBoxLayout(preview_page)
        prev_layout.setContentsMargins(0, 0, 0, 0)
        prev_layout.setSpacing(8)

        self._candidate_summary_label = QLabel("", preview_page)
        self._candidate_summary_label.setObjectName("P6Subtitle")
        self._candidate_summary_label.setWordWrap(True)
        prev_layout.addWidget(self._candidate_summary_label)

        summary_bar = QFrame(preview_page)
        summary_bar.setObjectName("P6SummaryBar")
        sum_layout = QHBoxLayout(summary_bar)
        sum_layout.setContentsMargins(10, 8, 10, 8)
        sum_layout.setSpacing(14)
        self._added_lbl = QLabel("新增 0", summary_bar)
        self._modified_lbl = QLabel("修改 0", summary_bar)
        self._deleted_lbl = QLabel("删除 0", summary_bar)
        self._unchanged_lbl = QLabel("未变化 0", summary_bar)
        for lbl in (
            self._added_lbl,
            self._modified_lbl,
            self._deleted_lbl,
            self._unchanged_lbl,
        ):
            sum_layout.addWidget(lbl)
        sum_layout.addStretch(1)
        prev_layout.addWidget(summary_bar)

        self._tree = QTreeWidget(preview_page)
        self._tree.setHeaderLabels(["分组 / 名称", "POSIX 相对路径", "说明"])
        self._tree.setColumnWidth(0, 200)
        self._tree.setColumnWidth(1, 280)
        prev_layout.addWidget(self._tree, stretch=1)

        self._confirm_feedback_label = QLabel("", preview_page)
        self._confirm_feedback_label.setObjectName("P6ErrorText")
        self._confirm_feedback_label.setWordWrap(True)
        self._confirm_feedback_label.hide()
        prev_layout.addWidget(self._confirm_feedback_label)
        self._stack.addWidget(preview_page)

        layout.addWidget(self._stack, stretch=1)

        # Footer buttons
        btn_row = QHBoxLayout()
        self._back_to_select_btn = QPushButton("重新选择目录", self)
        self._back_to_select_btn.setObjectName("P6NavButton")
        self._back_to_select_btn.clicked.connect(self._go_to_select)
        self._back_to_select_btn.hide()
        btn_row.addWidget(self._back_to_select_btn)
        btn_row.addStretch(1)

        self._scan_btn = QPushButton("扫描候选目录", self)
        self._scan_btn.setObjectName("P6PrimaryButton")
        self._scan_btn.clicked.connect(self.start_preview)
        btn_row.addWidget(self._scan_btn)

        self._confirm_btn = QPushButton("确认重新绑定", self)
        self._confirm_btn.setObjectName("P6PrimaryButton")
        self._confirm_btn.clicked.connect(self.start_confirm)
        self._confirm_btn.hide()
        btn_row.addWidget(self._confirm_btn)

        self._cancel_or_close_btn = QPushButton("关闭", self)
        self._cancel_or_close_btn.setObjectName("P6NavButton")
        self._cancel_or_close_btn.clicked.connect(self._handle_cancel_or_close)
        btn_row.addWidget(self._cancel_or_close_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.rebind_preview_progress.connect(self._on_progress)
        self._controller.rebind_preview_succeeded.connect(self._on_preview_succeeded)
        self._controller.rebind_preview_failed.connect(self._on_preview_failed)
        self._controller.rebind_preview_cancelled.connect(self._on_preview_cancelled)
        self._controller.rebind_confirm_progress.connect(self._on_progress)
        self._controller.rebind_confirm_succeeded.connect(self._on_confirm_succeeded)
        self._controller.rebind_confirm_failed.connect(self._on_confirm_failed)
        self._controller.rebind_confirm_cancelled.connect(self._on_confirm_cancelled)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.rebind_preview_progress, self._on_progress),
            (self._controller.rebind_preview_succeeded, self._on_preview_succeeded),
            (self._controller.rebind_preview_failed, self._on_preview_failed),
            (self._controller.rebind_preview_cancelled, self._on_preview_cancelled),
            (self._controller.rebind_confirm_progress, self._on_progress),
            (self._controller.rebind_confirm_succeeded, self._on_confirm_succeeded),
            (self._controller.rebind_confirm_failed, self._on_confirm_failed),
            (self._controller.rebind_confirm_cancelled, self._on_confirm_cancelled),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    # ------------------------------------------------------------ Public API

    @property
    def repo_id(self) -> str:
        return self._repo_id

    @property
    def state(self) -> RebindDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def candidate_path(self) -> str:
        return self._candidate_edit.text().strip()

    @property
    def preview(self) -> ChangePreview | None:
        return self._preview

    @property
    def last_error_code(self) -> str:
        return self._last_error_code

    @property
    def last_error_message(self) -> str:
        return self._last_error_message

    @property
    def confirmed_project(self) -> ProjectRecord | None:
        return self._confirmed_project

    @property
    def is_confirm_enabled(self) -> bool:
        return self._confirm_btn.isEnabled() and not self._confirm_btn.isHidden()

    def summary_texts(self) -> tuple[str, str, str, str]:
        return (
            self._added_lbl.text(),
            self._modified_lbl.text(),
            self._deleted_lbl.text(),
            self._unchanged_lbl.text(),
        )

    def set_candidate_path(self, path: str | Path) -> None:
        self._candidate_edit.setText(str(path))

    def trigger_preview(self) -> None:
        self.start_preview()

    def trigger_confirm(self) -> None:
        self.start_confirm()

    def trigger_cancel(self) -> None:
        self._handle_cancel_or_close()

    def cancel_and_close(self) -> None:
        self._close_after_settle = True
        if self._active_task_id is None:
            self._disconnect_controller()
            super().reject()
            return
        self._request_cancel()

    # ------------------------------------------------------------ Actions

    def _on_browse_clicked(self) -> None:
        if self._active_task_id is not None:
            return
        if self._directory_picker is not None:
            chosen = self._directory_picker(self, "选择新的工程根目录")
        else:
            chosen = QFileDialog.getExistingDirectory(
                self, "选择新的工程根目录", self.candidate_path
            )
        if chosen:
            self._candidate_edit.setText(chosen)

    def _update_select_controls(self) -> None:
        can_scan = bool(self.candidate_path) and self._state == "select"
        self._scan_btn.setEnabled(can_scan)

    def _go_to_select(self, feedback: str = "") -> None:
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._preview = None
        self._state = "select"
        self._stack.setCurrentIndex(0)
        self._back_to_select_btn.hide()
        self._confirm_btn.hide()
        self._scan_btn.show()
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)
        if feedback:
            self._select_feedback_label.setText(feedback)
            self._select_feedback_label.show()
        else:
            self._select_feedback_label.hide()
        self._update_select_controls()

    def start_preview(self) -> None:
        if self._active_task_id is not None or self._state != "select":
            return
        raw = self.candidate_path
        if not raw:
            self._go_to_select("请选择候选工程根目录。")
            return
        cand_path = Path(raw)
        if not cand_path.is_absolute():
            self._go_to_select("候选工程根目录必须是绝对路径。")
            return

        self._preview = None
        self._last_error_code = ""
        self._last_error_message = ""
        self._state = "previewing"
        self._active_task_kind = "preview"
        self._cancelling = False
        self._progress_label.setText("正在扫描候选目录...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(1)
        self._scan_btn.hide()
        self._confirm_btn.hide()
        self._back_to_select_btn.hide()
        self._cancel_or_close_btn.setText("取消")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.preview_rebind(self._repo_id, cand_path)
        if task_id is None:
            self._go_to_select("无法启动候选目录扫描任务，请稍后重试。")
            return
        self._active_task_id = task_id

    def start_confirm(self) -> None:
        if self._active_task_id is not None or self._state != "preview" or self._preview is None:
            return
        self._confirm_feedback_label.hide()
        self._last_error_code = ""
        self._last_error_message = ""
        self._state = "confirming"
        self._active_task_kind = "confirm"
        self._cancelling = False
        self._progress_label.setText("正在确认并更新工程绑定...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(1)
        self._scan_btn.hide()
        self._confirm_btn.hide()
        self._back_to_select_btn.hide()
        self._cancel_or_close_btn.setText("取消")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.confirm_rebind(self._repo_id, self._preview.token)
        if task_id is None:
            self._active_task_kind = None
            self._state = "preview"
            self._stack.setCurrentIndex(2)
            self._back_to_select_btn.show()
            self._confirm_btn.show()
            self._confirm_btn.setEnabled(True)
            self._cancel_or_close_btn.setText("关闭")
            self._cancel_or_close_btn.setEnabled(True)
            self._confirm_feedback_label.setText("当前工程正在执行其他操作，请稍后重试。")
            self._confirm_feedback_label.show()
            return
        self._active_task_id = task_id

    # ------------------------------------------------------------ Cancel & close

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

    def _on_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id:
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_preview_succeeded(
        self, task_id: int, repo_id: str, preview: ChangePreview
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "preview"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        if self._close_after_settle:
            self._disconnect_controller()
            super().reject()
            return

        self._preview = preview
        self._state = "preview"
        self._candidate_summary_label.setText(f"候选目录：{preview.root_path}")
        s = preview.summary
        self._added_lbl.setText(f"新增 {s.added}")
        self._modified_lbl.setText(f"修改 {s.modified}")
        self._deleted_lbl.setText(f"删除 {s.deleted}")
        self._unchanged_lbl.setText(f"未变化 {s.unchanged}")

        self._tree.clear()
        grouped: dict[ChangeStatus, list[FileChange]] = {
            "ADDED": [],
            "MODIFIED": [],
            "DELETED": [],
            "UNCHANGED": [],
        }
        for fc in preview.files:
            grouped[fc.status].append(fc)

        for status, label, expand_default in _GROUP_META:
            items = grouped[status]
            root = QTreeWidgetItem(self._tree, [f"{label}（{len(items)}）", "", ""])
            if items:
                _insert_posix_tree(root, items)
            root.setExpanded(expand_default and bool(items))

        self._confirm_feedback_label.hide()
        self._stack.setCurrentIndex(2)
        self._scan_btn.hide()
        self._back_to_select_btn.show()
        self._confirm_btn.show()
        self._confirm_btn.setEnabled(True)
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)

    def _on_preview_failed(
        self, task_id: int, repo_id: str, code: str, message: str
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "preview"
            or repo_id != self._repo_id
        ):
            return
        self._last_error_code = code
        self._last_error_message = message
        if self._close_after_settle:
            self._active_task_id = None
            self._active_task_kind = None
            self._disconnect_controller()
            super().reject()
            return
        self._go_to_select(message)

    def _on_preview_cancelled(self, task_id: int, repo_id: str) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "preview"
            or repo_id != self._repo_id
        ):
            return
        if self._close_after_settle:
            self._active_task_id = None
            self._active_task_kind = None
            self._disconnect_controller()
            super().reject()
            return
        self._go_to_select("候选目录扫描已取消。")

    def _on_confirm_succeeded(
        self,
        task_id: int,
        repo_id: str,
        project: ProjectRecord,
        _origin_still_active: bool,
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "confirm"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._preview = None
        self._confirmed_project = project
        self._disconnect_controller()
        super().accept()

    def _on_confirm_failed(
        self, task_id: int, repo_id: str, code: str, message: str
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "confirm"
            or repo_id != self._repo_id
        ):
            return
        self._last_error_code = code
        self._last_error_message = message
        if self._close_after_settle:
            self._active_task_id = None
            self._active_task_kind = None
            self._disconnect_controller()
            super().reject()
            return
        if code == "REPOSITORY_BUSY" and self._preview is not None:
            self._active_task_id = None
            self._active_task_kind = None
            self._cancelling = False
            self._state = "preview"
            self._stack.setCurrentIndex(2)
            self._back_to_select_btn.show()
            self._confirm_btn.show()
            self._confirm_btn.setEnabled(True)
            self._cancel_or_close_btn.setText("关闭")
            self._cancel_or_close_btn.setEnabled(True)
            self._confirm_feedback_label.setText(message)
            self._confirm_feedback_label.show()
            return
        self._go_to_select(message)

    def _on_confirm_cancelled(self, task_id: int, repo_id: str) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "confirm"
            or repo_id != self._repo_id
        ):
            return
        if self._close_after_settle:
            self._active_task_id = None
            self._active_task_kind = None
            self._disconnect_controller()
            super().reject()
            return
        self._go_to_select("重新绑定已取消，原目录绑定保持不变。")
