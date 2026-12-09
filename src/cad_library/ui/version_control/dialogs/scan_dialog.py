"""Dialog for workspace scanning progress, cancellation, and 4-group diff display."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QDialog,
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
    CommitRecord,
    FileChange,
    RemovalReason,
    TaskProgress,
)
from cad_library.ui.version_control.controller import (
    VersionControlController,
    format_progress_text,
    map_progress_to_bar,
)

ScanDialogState = Literal[
    "scanning", "committing", "cancelling", "result", "error", "cancelled", "stale"
]

_REMOVAL_REASON_LABELS: dict[RemovalReason, str] = {
    "TRACKING_DISABLED": "停止跟踪",
    "MISSING_FROM_WORKSPACE": "工作区路径缺失",
}

_GROUP_META: tuple[tuple[ChangeStatus, str, bool], ...] = (
    ("ADDED", "新增", True),
    ("MODIFIED", "修改", True),
    ("DELETED", "删除", True),
    ("UNCHANGED", "未变化", False),
)


def _format_removal_reason(reason: RemovalReason | None) -> str:
    if reason is None:
        return ""
    return _REMOVAL_REASON_LABELS.get(reason, str(reason))


def _insert_posix_tree(
    parent_item: QTreeWidgetItem,
    changes: list[FileChange],
) -> None:
    """Populate a hierarchical directory/file tree using POSIX relative paths."""
    dir_nodes: dict[tuple[str, ...], QTreeWidgetItem] = {}

    for fc in changes:
        parts = [seg for seg in fc.relative_path.split("/") if seg]
        if not parts:
            continue

        container = parent_item
        prefix: list[str] = []
        for folder_name in parts[:-1]:
            prefix.append(folder_name)
            key = tuple(prefix)
            folder_item = dir_nodes.get(key)
            if folder_item is None:
                folder_item = QTreeWidgetItem(container, [folder_name, "", ""])
                folder_item.setData(0, Qt.ItemDataRole.UserRole, ("dir", "/".join(prefix)))
                dir_nodes[key] = folder_item
            container = folder_item

        reason_text = _format_removal_reason(fc.removal_reason)
        file_item = QTreeWidgetItem(
            container, [parts[-1], fc.relative_path, reason_text]
        )
        file_item.setData(0, Qt.ItemDataRole.UserRole, ("file", fc.relative_path, fc.status))


class ScanChangesDialog(QDialog):
    """P6.3 workspace scan progress, 4-group diff display, and version commit dialog.

    - Displays live throttled progress with safe ``0..1000`` / indeterminate mapping.
    - Unifies Cancel button, top-right ``X``, and ``Esc`` onto cooperative cancel.
    - Displays 4 summary counters and 4 grouped trees (ADDED/MODIFIED/DELETED
      expanded by default; UNCHANGED collapsed by default and built lazily on expand).
    - Provides single-line commit message input and ``提交版本`` when valid changes
      are present, preserving the message across ``STALE_PREVIEW`` manual rescans.
    """

    def __init__(
        self,
        controller: VersionControlController,
        repo_id: str,
        project_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"扫描工作区变化 · {project_name}")
        self.setMinimumSize(680, 520)

        self._controller = controller
        self._repo_id = repo_id
        self._project_name = project_name
        self._state: ScanDialogState = "scanning"
        self._active_task_id: int | None = None
        self._active_task_kind: Literal["scan", "commit"] | None = None
        self._cancelling: bool = False
        self._close_after_settle: bool = False
        self._preview: ChangePreview | None = None
        self._preserved_message: str = ""
        self._last_commit: CommitRecord | None = None

        self._group_items: dict[ChangeStatus, QTreeWidgetItem] = {}
        self._unchanged_files: list[FileChange] = []
        self._unchanged_built: bool = False

        self._build_ui()
        self._connect_controller()
        self.start_scan()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self._stack = QStackedWidget(self)

        # Page 0: Scanning / Cancelling progress
        prog_page = QWidget(self._stack)
        prog_layout = QVBoxLayout(prog_page)
        prog_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.setSpacing(10)

        self._progress_label = QLabel("正在启动工作区扫描...", prog_page)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.addWidget(self._progress_label)

        self._progress_bar = QProgressBar(prog_page)
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setMinimumWidth(380)
        self._progress_bar.setTextVisible(False)
        prog_layout.addWidget(self._progress_bar)

        self._stack.addWidget(prog_page)

        # Page 1: Scan result (4 counters + zero-diff banner + 4-group tree)
        result_page = QWidget(self._stack)
        res_layout = QVBoxLayout(result_page)
        res_layout.setContentsMargins(0, 0, 0, 0)
        res_layout.setSpacing(10)

        summary_bar = QFrame(result_page)
        summary_bar.setObjectName("P6SummaryBar")
        sum_layout = QHBoxLayout(summary_bar)
        sum_layout.setContentsMargins(10, 8, 10, 8)
        sum_layout.setSpacing(16)

        self._added_label = QLabel("新增 0", summary_bar)
        self._modified_label = QLabel("修改 0", summary_bar)
        self._deleted_label = QLabel("删除 0", summary_bar)
        self._unchanged_label = QLabel("未变化 0", summary_bar)
        for lbl in (
            self._added_label,
            self._modified_label,
            self._deleted_label,
            self._unchanged_label,
        ):
            sum_layout.addWidget(lbl)
        sum_layout.addStretch(1)
        res_layout.addWidget(summary_bar)

        self._zero_diff_banner = QLabel(
            "工作区与当前版本一致，没有发现文件变化", result_page
        )
        self._zero_diff_banner.setObjectName("P6Subtitle")
        self._zero_diff_banner.hide()
        res_layout.addWidget(self._zero_diff_banner)

        self._tree = QTreeWidget(result_page)
        self._tree.setHeaderLabels(["分组 / 名称", "POSIX 相对路径", "说明"])
        self._tree.setColumnWidth(0, 220)
        self._tree.setColumnWidth(1, 290)
        self._tree.itemExpanded.connect(self._on_item_expanded)
        res_layout.addWidget(self._tree, stretch=1)

        # Commit section (single message input + save reminder + inline feedback)
        commit_box = QFrame(result_page)
        commit_box.setObjectName("P6SummaryBar")
        commit_layout = QVBoxLayout(commit_box)
        commit_layout.setContentsMargins(10, 8, 10, 8)
        commit_layout.setSpacing(6)

        hint_lbl = QLabel(
            "提交前请先在 CAD 软件中保存工程文件；提交将确认以上整工程变化。",
            commit_box,
        )
        hint_lbl.setObjectName("P6CardMeta")
        hint_lbl.setWordWrap(True)
        commit_layout.addWidget(hint_lbl)

        msg_row = QHBoxLayout()
        msg_row.setSpacing(8)
        msg_lbl = QLabel("提交备注：", commit_box)
        msg_row.addWidget(msg_lbl)

        self._message_edit = QLineEdit(commit_box)
        self._message_edit.setPlaceholderText("说明本次工程修改（必填）")
        self._message_edit.textChanged.connect(self._on_message_changed)
        msg_row.addWidget(self._message_edit, stretch=1)
        commit_layout.addLayout(msg_row)

        self._commit_feedback_label = QLabel("", commit_box)
        self._commit_feedback_label.setObjectName("P6ErrorText")
        self._commit_feedback_label.setWordWrap(True)
        self._commit_feedback_label.hide()
        commit_layout.addWidget(self._commit_feedback_label)

        res_layout.addWidget(commit_box)

        self._stack.addWidget(result_page)

        # Page 2: Error / Cancelled / Stale feedback
        msg_page = QWidget(self._stack)
        msg_layout = QVBoxLayout(msg_page)
        msg_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        msg_layout.setSpacing(8)
        self._message_label = QLabel("", msg_page)
        self._message_label.setObjectName("P6ErrorText")
        self._message_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message_label.setWordWrap(True)
        msg_layout.addWidget(self._message_label)
        self._stack.addWidget(msg_page)

        layout.addWidget(self._stack, stretch=1)

        # Footer buttons: Cancel (while running) or Rescan + Commit + Close (when settled)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._rescan_btn = QPushButton("重新扫描", self)
        self._rescan_btn.setObjectName("P6NavButton")
        self._rescan_btn.clicked.connect(self.start_scan)
        self._rescan_btn.hide()
        btn_row.addWidget(self._rescan_btn)

        self._commit_btn = QPushButton("提交版本", self)
        self._commit_btn.setObjectName("P6PrimaryButton")
        self._commit_btn.setEnabled(False)
        self._commit_btn.clicked.connect(self.start_commit)
        self._commit_btn.hide()
        btn_row.addWidget(self._commit_btn)

        self._cancel_or_close_btn = QPushButton("取消扫描", self)
        self._cancel_or_close_btn.clicked.connect(self._handle_cancel_or_close)
        btn_row.addWidget(self._cancel_or_close_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.scan_progress.connect(self._on_scan_progress)
        self._controller.scan_succeeded.connect(self._on_scan_succeeded)
        self._controller.scan_failed.connect(self._on_scan_failed)
        self._controller.scan_cancelled.connect(self._on_scan_cancelled)
        self._controller.scan_settled.connect(self._on_scan_settled)
        self._controller.commit_progress.connect(self._on_commit_progress)
        self._controller.commit_succeeded.connect(self._on_commit_succeeded)
        self._controller.commit_failed.connect(self._on_commit_failed)
        self._controller.commit_cancelled.connect(self._on_commit_cancelled)
        self._controller.repo_busy_changed.connect(self._on_repo_busy_changed)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.scan_progress, self._on_scan_progress),
            (self._controller.scan_succeeded, self._on_scan_succeeded),
            (self._controller.scan_failed, self._on_scan_failed),
            (self._controller.scan_cancelled, self._on_scan_cancelled),
            (self._controller.scan_settled, self._on_scan_settled),
            (self._controller.commit_progress, self._on_commit_progress),
            (self._controller.commit_succeeded, self._on_commit_succeeded),
            (self._controller.commit_failed, self._on_commit_failed),
            (self._controller.commit_cancelled, self._on_commit_cancelled),
            (self._controller.repo_busy_changed, self._on_repo_busy_changed),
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
    def state(self) -> ScanDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def preview(self) -> ChangePreview | None:
        return self._preview

    @property
    def progress_text(self) -> str:
        return self._progress_label.text()

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    @property
    def message_text(self) -> str:
        return self._message_label.text()

    @property
    def is_zero_diff_visible(self) -> bool:
        return not self._zero_diff_banner.isHidden()

    @property
    def is_unchanged_built(self) -> bool:
        return self._unchanged_built

    @property
    def tree(self) -> QTreeWidget:
        return self._tree

    @property
    def commit_message(self) -> str:
        return self._message_edit.text()

    @property
    def preserved_message(self) -> str:
        return self._preserved_message

    @property
    def commit_feedback_text(self) -> str:
        return self._commit_feedback_label.text()

    @property
    def is_commit_enabled(self) -> bool:
        return self._commit_btn.isEnabled()

    @property
    def last_commit(self) -> CommitRecord | None:
        return self._last_commit

    def set_commit_message(self, text: str) -> None:
        self._message_edit.setText(text)

    def trigger_commit(self) -> None:
        self.start_commit()

    def summary_texts(self) -> tuple[str, str, str, str]:
        return (
            self._added_label.text(),
            self._modified_label.text(),
            self._deleted_label.text(),
            self._unchanged_label.text(),
        )

    def group_item(self, status: ChangeStatus) -> QTreeWidgetItem | None:
        return self._group_items.get(status)

    def expand_unchanged_group(self) -> None:
        item = self._group_items.get("UNCHANGED")
        if item is not None:
            item.setExpanded(True)

    def trigger_cancel(self) -> None:
        self._handle_cancel_or_close()

    def cancel_and_close(self) -> None:
        """Cancel any active task and close the dialog once it settles."""
        self._close_after_settle = True
        if self._active_task_id is None:
            self._disconnect_controller()
            super().reject()
            return
        self._request_cancel()

    def trigger_rescan(self) -> None:
        self.start_scan()

    def invalidate_results(self, notice: str) -> None:
        """Clear displayed scan results after file type configuration changes."""
        self._preserved_message = self._message_edit.text()
        self._preview = None
        self._tree.clear()
        self._group_items.clear()
        self._unchanged_files.clear()
        self._unchanged_built = False
        self._commit_feedback_label.hide()
        self._commit_btn.hide()
        self._commit_btn.setEnabled(False)
        if self._active_task_id is None:
            self._state = "stale"
            self._message_label.setText(notice)
            self._stack.setCurrentIndex(2)
            self._rescan_btn.show()
            self._cancel_or_close_btn.setText("关闭")
            self._cancel_or_close_btn.setEnabled(True)

    def _has_committable_changes(self) -> bool:
        if self._preview is None or self._preview.repo_id != self._repo_id:
            return False
        s = self._preview.summary
        return (s.added + s.modified + s.deleted) > 0

    def _update_commit_button_state(self) -> None:
        raw_msg = self._message_edit.text()
        valid_msg = bool(raw_msg.strip()) and "\x00" not in raw_msg
        can_commit = (
            self._state == "result"
            and self._active_task_id is None
            and self._has_committable_changes()
            and valid_msg
            and self._controller.active_repo_id == self._repo_id
            and not self._controller.is_repo_busy(self._repo_id)
        )
        self._commit_btn.setEnabled(can_commit)

    def _on_message_changed(self, text: str) -> None:
        self._preserved_message = text
        if "\x00" in text:
            self._commit_feedback_label.setText("提交备注不能包含无效控制字符。")
            self._commit_feedback_label.show()
        elif self._commit_feedback_label.isVisible() and text.strip():
            self._commit_feedback_label.hide()
        self._update_commit_button_state()

    def _on_repo_busy_changed(self, repo_id: str, _is_busy: bool) -> None:
        if repo_id == self._repo_id:
            self._update_commit_button_state()

    def start_scan(self) -> None:
        """Start (or restart) an asynchronous scan for this repository."""
        if self._active_task_id is not None:
            return

        if self._message_edit.text():
            self._preserved_message = self._message_edit.text()

        self._preview = None
        self._tree.clear()
        self._group_items.clear()
        self._unchanged_files.clear()
        self._unchanged_built = False
        self._commit_feedback_label.hide()

        self._state = "scanning"
        self._active_task_kind = "scan"
        self._cancelling = False
        self._progress_label.setText("正在启动工作区扫描...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(0)
        self._rescan_btn.hide()
        self._commit_btn.hide()
        self._commit_btn.setEnabled(False)
        self._cancel_or_close_btn.setText("取消扫描")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.scan_changes(self._repo_id)
        if task_id is None:
            self._show_terminal_message("error", "当前工程正在执行其他操作，请稍后重试。")
            return
        self._active_task_id = task_id

    def start_commit(self) -> None:
        """Start an asynchronous commit using the current validated ChangePreview."""
        if self._active_task_id is not None or self._state != "result":
            return
        if self._preview is None or not self._has_committable_changes():
            self._update_commit_button_state()
            return

        raw_msg = self._message_edit.text()
        self._preserved_message = raw_msg
        if "\x00" in raw_msg or not raw_msg.strip():
            self._commit_feedback_label.setText("请输入有效的提交备注（非空且不含无效字符）。")
            self._commit_feedback_label.show()
            self._update_commit_button_state()
            return

        if self._controller.active_repo_id != self._repo_id:
            self._update_commit_button_state()
            return

        self._commit_feedback_label.hide()
        self._state = "committing"
        self._active_task_kind = "commit"
        self._cancelling = False
        self._progress_label.setText("正在提交工程版本...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(0)
        self._rescan_btn.hide()
        self._commit_btn.hide()
        self._commit_btn.setEnabled(False)
        self._cancel_or_close_btn.setText("取消提交")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.commit_version(
            self._repo_id, self._preview.token, raw_msg
        )
        if task_id is None:
            # Repo busy before submission accepted: keep current valid preview & message.
            self._active_task_kind = None
            self._state = "result"
            self._stack.setCurrentIndex(1)
            self._rescan_btn.show()
            self._commit_btn.show()
            self._cancel_or_close_btn.setText("关闭")
            self._cancel_or_close_btn.setEnabled(True)
            self._commit_feedback_label.setText("当前工程正在执行其他操作，请稍后重试。")
            self._commit_feedback_label.show()
            self._update_commit_button_state()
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
        """Intercept Esc key so it routes through the unified cancel command."""
        self._handle_cancel_or_close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Intercept top-right X button so busy scans are cancelled cooperatively."""
        if self._active_task_id is not None:
            event.ignore()
            self._request_cancel()
            return
        self._disconnect_controller()
        super().closeEvent(event)

    # ------------------------------------------------------------ Result rendering

    def _render_preview(self, preview: ChangePreview) -> None:
        self._preview = preview
        self._state = "result"
        self._tree.clear()
        self._group_items.clear()
        self._unchanged_files = []
        self._unchanged_built = False

        s = preview.summary
        self._added_label.setText(f"新增 {s.added}")
        self._modified_label.setText(f"修改 {s.modified}")
        self._deleted_label.setText(f"删除 {s.deleted}")
        self._unchanged_label.setText(f"未变化 {s.unchanged}")

        is_zero_diff = s.added == 0 and s.modified == 0 and s.deleted == 0
        self._zero_diff_banner.setVisible(is_zero_diff)

        grouped: dict[ChangeStatus, list[FileChange]] = {
            "ADDED": [],
            "MODIFIED": [],
            "DELETED": [],
            "UNCHANGED": [],
        }
        for fc in preview.files:
            grouped[fc.status].append(fc)

        for status, label, expand_by_default in _GROUP_META:
            items = grouped[status]
            root = QTreeWidgetItem(self._tree, [f"{label}（{len(items)}）", "", ""])
            root.setData(0, Qt.ItemDataRole.UserRole, ("group", status))
            self._group_items[status] = root

            if status == "UNCHANGED":
                self._unchanged_files = items
                if items:
                    # Lightweight placeholder so expand arrow appears; tree built on expand.
                    placeholder = QTreeWidgetItem(root, ["展开查看未变化文件...", "", ""])
                    placeholder.setData(0, Qt.ItemDataRole.UserRole, ("placeholder",))
                root.setExpanded(False)
            else:
                if items:
                    _insert_posix_tree(root, items)
                    root.setExpanded(expand_by_default)
                    self._expand_all_descendants(root)
                else:
                    root.setExpanded(False)

        self._stack.setCurrentIndex(1)
        self._rescan_btn.show()
        self._commit_btn.show()
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)
        if self._preserved_message and self._message_edit.text() != self._preserved_message:
            self._message_edit.setText(self._preserved_message)
        self._update_commit_button_state()

    @staticmethod
    def _expand_all_descendants(item: QTreeWidgetItem) -> None:
        for idx in range(item.childCount()):
            child = item.child(idx)
            if child is not None:
                child.setExpanded(True)
                ScanChangesDialog._expand_all_descendants(child)

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        if self._unchanged_built:
            return
        if item is not self._group_items.get("UNCHANGED"):
            return
        # Remove placeholder and build UNCHANGED subtree lazily on first expand.
        while item.childCount() > 0:
            item.takeChild(0)
        if self._unchanged_files:
            _insert_posix_tree(item, self._unchanged_files)
            self._expand_all_descendants(item)
        self._unchanged_built = True

    def _show_terminal_message(
        self, state: Literal["error", "cancelled", "stale"], message: str
    ) -> None:
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._state = state
        self._message_label.setText(message)
        self._stack.setCurrentIndex(2)
        self._rescan_btn.show()
        self._commit_btn.hide()
        self._commit_btn.setEnabled(False)
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)

    # ------------------------------------------------------------ Controller slots

    def _on_scan_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id or self._active_task_kind != "scan":
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_scan_succeeded(
        self, task_id: int, repo_id: str, preview: ChangePreview
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "scan"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._render_preview(preview)

    def _on_scan_failed(
        self, task_id: int, repo_id: str, _code: str, message: str
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "scan"
            or repo_id != self._repo_id
        ):
            return
        self._show_terminal_message("error", message)

    def _on_scan_cancelled(self, task_id: int, repo_id: str) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "scan"
            or repo_id != self._repo_id
        ):
            return
        if self._close_after_settle or self._controller.active_repo_id != self._repo_id:
            self._active_task_id = None
            self._active_task_kind = None
            self._cancelling = False
            self._preview = None
            self._disconnect_controller()
            super().reject()
            return
        self._show_terminal_message("cancelled", "扫描已取消。")

    def _on_scan_settled(self, task_id: int, repo_id: str) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "scan"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._preview = None
        if self._close_after_settle or self._controller.active_repo_id != self._repo_id:
            self._disconnect_controller()
            super().reject()
            return
        self._show_terminal_message(
            "stale", "工程状态或文件类型配置已变化，旧扫描结果已失效，请重新扫描。"
        )

    def _on_commit_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id or self._active_task_kind != "commit":
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_commit_succeeded(
        self,
        task_id: int,
        repo_id: str,
        commit: CommitRecord,
        _origin_still_active: bool,
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "commit"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._preview = None
        self._preserved_message = ""
        self._last_commit = commit
        self._disconnect_controller()
        super().accept()

    def _on_commit_failed(
        self, task_id: int, repo_id: str, code: str, message: str
    ) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "commit"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False

        if self._close_after_settle or self._controller.active_repo_id != self._repo_id:
            self._preview = None
            self._disconnect_controller()
            super().reject()
            return

        # Pre-consumption errors preserve valid preview & message (§6.6).
        if code in ("INVALID_ARGUMENT", "REPOSITORY_BUSY") and self._preview is not None:
            self._state = "result"
            self._stack.setCurrentIndex(1)
            self._rescan_btn.show()
            self._commit_btn.show()
            self._cancel_or_close_btn.setText("关闭")
            self._cancel_or_close_btn.setEnabled(True)
            self._commit_feedback_label.setText(message)
            self._commit_feedback_label.show()
            self._update_commit_button_state()
            return

        # All other failures invalidate the old preview while preserving the user's message.
        self._preview = None
        self._tree.clear()
        self._group_items.clear()
        self._unchanged_files.clear()
        self._unchanged_built = False

        if code == "STALE_PREVIEW":
            self._show_terminal_message(
                "stale",
                f"{message}\n已保留提交备注，请点击「重新扫描」并在确认新结果后再次提交。",
            )
            return

        if code == "NO_CHANGES":
            self._show_terminal_message("error", "没有可提交的文件变化。")
            return

        if code == "PROJECT_NOT_FOUND":
            self._show_terminal_message(
                "error", f"{message}\n请返回工程列表刷新工程状态。"
            )
            return

        self._show_terminal_message(
            "error",
            f"{message}\n如无法确认是否已提交，请先刷新提交历史核对后再决定是否重新扫描。",
        )

    def _on_commit_cancelled(self, task_id: int, repo_id: str) -> None:
        if (
            task_id != self._active_task_id
            or self._active_task_kind != "commit"
            or repo_id != self._repo_id
        ):
            return
        self._active_task_id = None
        self._active_task_kind = None
        self._cancelling = False
        self._preview = None
        self._tree.clear()
        self._group_items.clear()
        self._unchanged_files.clear()
        self._unchanged_built = False
        if self._close_after_settle or self._controller.active_repo_id != self._repo_id:
            self._disconnect_controller()
            super().reject()
            return
        self._show_terminal_message(
            "cancelled", "提交已取消。已保留提交备注，重新提交前请先重新扫描。"
        )
