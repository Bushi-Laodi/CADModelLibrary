"""Read-only modal dialog for comparing any two commits of a repository."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import CommitRecord, FileChange
from cad_library.ui.version_control.controller import VersionControlController
from cad_library.ui.version_control.dialogs.snapshot_dialog import _format_size

CompareDialogState = Literal["idle", "comparing", "result", "empty", "error", "cancelled"]

_GROUPS: tuple[tuple[str, str], ...] = (
    ("ADDED", "新增"),
    ("MODIFIED", "修改"),
    ("DELETED", "删除"),
)


def _format_change_size(change: FileChange) -> str:
    if change.status == "ADDED" and change.after is not None:
        return _format_size(change.after.size_bytes)
    if change.status == "DELETED" and change.before is not None:
        return _format_size(change.before.size_bytes)
    if change.status == "MODIFIED":
        before_txt = _format_size(change.before.size_bytes) if change.before else "-"
        after_txt = _format_size(change.after.size_bytes) if change.after else "-"
        return f"{before_txt} → {after_txt}"
    return ""


class CompareVersionsDialog(QDialog):
    """Select base & target commits, swap direction, and display 3-group diffs."""

    def __init__(
        self,
        controller: VersionControlController,
        repo_id: str,
        project_name: str,
        commits: list[CommitRecord],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"比较版本 · {project_name}")
        self.setMinimumSize(680, 480)

        self._controller = controller
        self._repo_id = repo_id
        self._commits = sorted(commits, key=lambda c: c.version_number, reverse=True)
        self._state: CompareDialogState = "idle"
        self._active_task_id: int | None = None
        self._changes: tuple[FileChange, ...] = ()
        self._group_items: dict[str, QTreeWidgetItem] = {}
        self._error_message: str = ""

        self._build_ui()
        self._populate_combos()
        self._connect_controller()
        self._update_controls()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # Selection bar: base combo + swap + target combo + compare button
        selector_frame = QFrame(self)
        selector_frame.setObjectName("P6SummaryBar")
        sel_layout = QHBoxLayout(selector_frame)
        sel_layout.setContentsMargins(10, 8, 10, 8)
        sel_layout.setSpacing(8)

        sel_layout.addWidget(QLabel("基准版本：", selector_frame))
        self._base_combo = QComboBox(selector_frame)
        self._base_combo.currentIndexChanged.connect(self._on_selection_changed)
        sel_layout.addWidget(self._base_combo, stretch=1)

        self._swap_btn = QPushButton("⇄ 交换方向", selector_frame)
        self._swap_btn.setObjectName("P6NavButton")
        self._swap_btn.clicked.connect(self.swap_direction)
        sel_layout.addWidget(self._swap_btn)

        sel_layout.addWidget(QLabel("目标版本：", selector_frame))
        self._target_combo = QComboBox(selector_frame)
        self._target_combo.currentIndexChanged.connect(self._on_selection_changed)
        sel_layout.addWidget(self._target_combo, stretch=1)

        self._compare_btn = QPushButton("比较", selector_frame)
        self._compare_btn.setObjectName("P6PrimaryButton")
        self._compare_btn.clicked.connect(self.start_compare)
        sel_layout.addWidget(self._compare_btn)

        layout.addWidget(selector_frame)

        self._hint_label = QLabel("", self)
        self._hint_label.setObjectName("P6ErrorText")
        self._hint_label.hide()
        layout.addWidget(self._hint_label)

        self._stack = QStackedWidget(self)

        # Page 0: Idle prompt
        idle_page = QWidget(self._stack)
        idle_layout = QVBoxLayout(idle_page)
        idle_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        idle_lbl = QLabel("选择基准版本和目标版本后点击「比较」查看文件变化。", idle_page)
        idle_lbl.setObjectName("P6Subtitle")
        idle_layout.addWidget(idle_lbl)
        self._stack.addWidget(idle_page)

        # Page 1: Comparing
        loading_page = QWidget(self._stack)
        loading_layout = QVBoxLayout(loading_page)
        loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_lbl = QLabel("正在比较...", loading_page)
        loading_lbl.setObjectName("P6Subtitle")
        loading_layout.addWidget(loading_lbl)
        self._stack.addWidget(loading_page)

        # Page 2: Result (3 counters + 3-group tree)
        result_page = QWidget(self._stack)
        res_layout = QVBoxLayout(result_page)
        res_layout.setContentsMargins(0, 0, 0, 0)
        res_layout.setSpacing(8)

        summary_bar = QFrame(result_page)
        summary_bar.setObjectName("P6SummaryBar")
        sum_layout = QHBoxLayout(summary_bar)
        sum_layout.setContentsMargins(10, 8, 10, 8)
        sum_layout.setSpacing(16)

        self._direction_label = QLabel("", summary_bar)
        self._direction_label.setStyleSheet("font-weight: 600; color: #204ca5;")
        sum_layout.addWidget(self._direction_label)

        self._added_label = QLabel("新增 0", summary_bar)
        self._added_label.setObjectName("P6PillAdded")
        self._modified_label = QLabel("修改 0", summary_bar)
        self._modified_label.setObjectName("P6PillModified")
        self._deleted_label = QLabel("删除 0", summary_bar)
        self._deleted_label.setObjectName("P6PillDeleted")
        for lbl in (self._added_label, self._modified_label, self._deleted_label):
            sum_layout.addWidget(lbl)
        sum_layout.addStretch(1)
        res_layout.addWidget(summary_bar)

        self._tree = QTreeWidget(result_page)
        self._tree.setHeaderLabels(["分组 / 相对路径", "大小"])
        self._tree.setColumnWidth(0, 460)
        res_layout.addWidget(self._tree, stretch=1)
        self._stack.addWidget(result_page)

        # Page 3: Empty diff
        empty_page = QWidget(self._stack)
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label = QLabel("两个版本没有文件变化", empty_page)
        self._empty_label.setObjectName("P6Subtitle")
        empty_layout.addWidget(self._empty_label)
        self._stack.addWidget(empty_page)

        # Page 4: Error / Cancelled
        error_page = QWidget(self._stack)
        error_layout = QVBoxLayout(error_page)
        error_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error_label = QLabel("", error_page)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        self._error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        error_layout.addWidget(self._error_label)
        self._stack.addWidget(error_page)

        layout.addWidget(self._stack, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("关闭", self)
        close_btn.setObjectName("P6NavButton")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _populate_combos(self) -> None:
        self._base_combo.blockSignals(True)
        self._target_combo.blockSignals(True)
        self._base_combo.clear()
        self._target_combo.clear()
        for commit in self._commits:
            label = f"V{commit.version_number} · {commit.message}"
            self._base_combo.addItem(label, commit.commit_id)
            self._target_combo.addItem(label, commit.commit_id)
        if len(self._commits) >= 2:
            # Default to latest two versions: older as base (index 1), newer as target (index 0).
            self._base_combo.setCurrentIndex(1)
            self._target_combo.setCurrentIndex(0)
        elif self._commits:
            self._base_combo.setCurrentIndex(0)
            self._target_combo.setCurrentIndex(0)
        self._base_combo.blockSignals(False)
        self._target_combo.blockSignals(False)

    def _connect_controller(self) -> None:
        self._controller.compare_succeeded.connect(self._on_compare_succeeded)
        self._controller.compare_failed.connect(self._on_compare_failed)
        self._controller.compare_cancelled.connect(self._on_compare_cancelled)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.compare_succeeded, self._on_compare_succeeded),
            (self._controller.compare_failed, self._on_compare_failed),
            (self._controller.compare_cancelled, self._on_compare_cancelled),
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
    def state(self) -> CompareDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def base_commit_id(self) -> str:
        data = self._base_combo.currentData()
        return str(data) if data is not None else ""

    @property
    def target_commit_id(self) -> str:
        data = self._target_combo.currentData()
        return str(data) if data is not None else ""

    @property
    def is_compare_enabled(self) -> bool:
        return self._compare_btn.isEnabled()

    @property
    def changes(self) -> tuple[FileChange, ...]:
        return self._changes

    @property
    def error_message(self) -> str:
        return self._error_message

    @property
    def empty_text(self) -> str:
        return self._empty_label.text()

    def summary_texts(self) -> tuple[str, str, str]:
        return (
            self._added_label.text(),
            self._modified_label.text(),
            self._deleted_label.text(),
        )

    def group_paths(self, status: str) -> list[str]:
        group = self._group_items.get(status)
        if group is None:
            return []
        return [
            group.child(idx).text(0)
            for idx in range(group.childCount())
            if group.child(idx) is not None
        ]

    def select_commits(self, base_commit_id: str, target_commit_id: str) -> None:
        base_idx = self._base_combo.findData(base_commit_id)
        target_idx = self._target_combo.findData(target_commit_id)
        if base_idx >= 0:
            self._base_combo.setCurrentIndex(base_idx)
        if target_idx >= 0:
            self._target_combo.setCurrentIndex(target_idx)

    def swap_direction(self) -> None:
        base_idx = self._base_combo.currentIndex()
        target_idx = self._target_combo.currentIndex()
        self._base_combo.blockSignals(True)
        self._target_combo.blockSignals(True)
        self._base_combo.setCurrentIndex(target_idx)
        self._target_combo.setCurrentIndex(base_idx)
        self._base_combo.blockSignals(False)
        self._target_combo.blockSignals(False)
        self._on_selection_changed()

    def trigger_compare(self) -> None:
        self.start_compare()

    # ------------------------------------------------------------ Internal logic

    def _cancel_active_compare(self) -> None:
        if self._active_task_id is not None:
            task_id = self._active_task_id
            self._active_task_id = None
            self._controller.cancel_task(task_id)

    def _on_selection_changed(self) -> None:
        # Invalidate any in-flight comparison when selection changes (§2).
        self._cancel_active_compare()
        self._changes = ()
        self._tree.clear()
        self._group_items.clear()
        self._state = "idle"
        self._stack.setCurrentIndex(0)
        self._update_controls()

    def _update_controls(self) -> None:
        base_id = self.base_commit_id
        target_id = self.target_commit_id
        same_version = bool(base_id and base_id == target_id)
        can_compare = bool(base_id and target_id and not same_version)
        self._compare_btn.setEnabled(can_compare)
        self._swap_btn.setEnabled(len(self._commits) >= 2)
        if same_version:
            self._hint_label.setText("基准版本与目标版本相同，请选择两个不同的版本。")
            self._hint_label.show()
        else:
            self._hint_label.hide()

    def _version_label(self, commit_id: str) -> str:
        for c in self._commits:
            if c.commit_id == commit_id:
                return f"V{c.version_number}"
        return commit_id

    def start_compare(self) -> None:
        base_id = self.base_commit_id
        target_id = self.target_commit_id
        if not base_id or not target_id or base_id == target_id:
            self._update_controls()
            return

        self._cancel_active_compare()
        self._changes = ()
        self._error_message = ""
        self._state = "comparing"
        self._stack.setCurrentIndex(1)

        task_id = self._controller.compare_versions(self._repo_id, base_id, target_id)
        if task_id is None:
            self._state = "error"
            self._error_message = "无法启动版本比较任务。"
            self._error_label.setText(self._error_message)
            self._stack.setCurrentIndex(4)
            return
        self._active_task_id = task_id

    # ------------------------------------------------------------ Controller slots

    def _on_compare_succeeded(
        self,
        task_id: int,
        repo_id: str,
        base_commit_id: str,
        target_commit_id: str,
        changes: tuple[FileChange, ...],
    ) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        if base_commit_id != self.base_commit_id or target_commit_id != self.target_commit_id:
            return
        self._active_task_id = None
        self._changes = changes
        self._error_message = ""

        if not changes:
            self._state = "empty"
            self._tree.clear()
            self._group_items.clear()
            self._stack.setCurrentIndex(3)
            return

        self._state = "result"
        self._tree.clear()
        self._group_items.clear()

        grouped: dict[str, list[FileChange]] = {"ADDED": [], "MODIFIED": [], "DELETED": []}
        for fc in changes:
            if fc.status in grouped:
                grouped[fc.status].append(fc)

        self._direction_label.setText(
            f"{self._version_label(base_commit_id)} → {self._version_label(target_commit_id)}"
        )
        self._added_label.setText(f"新增 {len(grouped['ADDED'])}")
        self._modified_label.setText(f"修改 {len(grouped['MODIFIED'])}")
        self._deleted_label.setText(f"删除 {len(grouped['DELETED'])}")

        for status_key, label_cn in _GROUPS:
            items = grouped[status_key]
            group_item = QTreeWidgetItem(self._tree, [f"{label_cn}（{len(items)}）", ""])
            self._group_items[status_key] = group_item
            for fc in items:
                child = QTreeWidgetItem(
                    group_item, [fc.relative_path, _format_change_size(fc)]
                )
                child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            group_item.setExpanded(bool(items))

        self._stack.setCurrentIndex(2)

    def _on_compare_failed(
        self, task_id: int, repo_id: str, _code: str, message: str
    ) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        self._active_task_id = None
        self._state = "error"
        self._error_message = message
        self._error_label.setText(f"比较失败：{message}")
        self._stack.setCurrentIndex(4)

    def _on_compare_cancelled(self, task_id: int, repo_id: str) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        self._active_task_id = None
        self._state = "cancelled"
        self._error_label.setText("版本比较已取消。")
        self._stack.setCurrentIndex(4)

    def reject(self) -> None:
        self._cancel_active_compare()
        self._disconnect_controller()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._cancel_active_compare()
        self._disconnect_controller()
        super().closeEvent(event)
