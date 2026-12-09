"""Read-only modal dialog displaying repository integrity verification results."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import TaskProgress, VerificationIssue, VerifyReport
from cad_library.ui.version_control.controller import (
    VersionControlController,
    format_progress_text,
    map_progress_to_bar,
)

VerifyDialogState = Literal["verifying", "cancelling", "passed", "issues", "error", "cancelled"]


class VerifyRepositoryDialog(QDialog):
    """Run ``verify_repository`` in background and display pass/issues/error report."""

    def __init__(
        self,
        controller: VersionControlController,
        repo_id: str,
        project_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"仓库完整性检查 · {project_name}")
        self.setMinimumSize(640, 420)

        self._controller = controller
        self._repo_id = repo_id
        self._state: VerifyDialogState = "verifying"
        self._active_task_id: int | None = None
        self._cancelling: bool = False
        self._close_after_settle: bool = False
        self._report: VerifyReport | None = None
        self._error_message: str = ""

        self._build_ui()
        self._connect_controller()
        self.start_verify()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self._stack = QStackedWidget(self)

        # Page 0: Verifying progress
        prog_page = QWidget(self._stack)
        prog_layout = QVBoxLayout(prog_page)
        prog_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.setSpacing(10)

        self._progress_label = QLabel("正在检查仓库完整性...", prog_page)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prog_layout.addWidget(self._progress_label)

        self._progress_bar = QProgressBar(prog_page)
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setMinimumWidth(360)
        self._progress_bar.setTextVisible(False)
        prog_layout.addWidget(self._progress_bar)
        self._stack.addWidget(prog_page)

        # Page 1: Passed
        pass_page = QWidget(self._stack)
        pass_layout = QVBoxLayout(pass_page)
        pass_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pass_layout.setSpacing(8)
        self._pass_label = QLabel("检查通过：未发现提交、快照或对象完整性问题。", pass_page)
        self._pass_label.setStyleSheet("font-size: 15px; font-weight: 700; color: #145937;")
        self._pass_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pass_label.setWordWrap(True)
        pass_layout.addWidget(self._pass_label)
        self._stack.addWidget(pass_page)

        # Page 2: Issues table
        issues_page = QWidget(self._stack)
        issues_layout = QVBoxLayout(issues_page)
        issues_layout.setContentsMargins(0, 0, 0, 0)
        issues_layout.setSpacing(8)

        self._issues_summary = QLabel("", issues_page)
        self._issues_summary.setObjectName("P6ErrorText")
        issues_layout.addWidget(self._issues_summary)

        self._table = QTableWidget(0, 4, issues_page)
        self._table.setHorizontalHeaderLabels(["问题码", "提交", "相对路径 / 对象", "说明"])
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.verticalHeader().setVisible(False)
        header = self._table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(2, 180)
        issues_layout.addWidget(self._table, stretch=1)
        self._stack.addWidget(issues_page)

        # Page 3: Error / Cancelled
        err_page = QWidget(self._stack)
        err_layout = QVBoxLayout(err_page)
        err_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error_label = QLabel("", err_page)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        self._error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        err_layout.addWidget(self._error_label)
        self._stack.addWidget(err_page)

        layout.addWidget(self._stack, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._retry_btn = QPushButton("重新检查", self)
        self._retry_btn.setObjectName("P6NavButton")
        self._retry_btn.clicked.connect(self.start_verify)
        self._retry_btn.hide()
        btn_row.addWidget(self._retry_btn)

        self._cancel_or_close_btn = QPushButton("取消检查", self)
        self._cancel_or_close_btn.setObjectName("P6NavButton")
        self._cancel_or_close_btn.clicked.connect(self._handle_cancel_or_close)
        btn_row.addWidget(self._cancel_or_close_btn)

        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.verify_progress.connect(self._on_progress)
        self._controller.verify_succeeded.connect(self._on_succeeded)
        self._controller.verify_failed.connect(self._on_failed)
        self._controller.verify_cancelled.connect(self._on_cancelled)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.verify_progress, self._on_progress),
            (self._controller.verify_succeeded, self._on_succeeded),
            (self._controller.verify_failed, self._on_failed),
            (self._controller.verify_cancelled, self._on_cancelled),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    @property
    def repo_id(self) -> str:
        return self._repo_id

    @property
    def state(self) -> VerifyDialogState:
        return self._state

    @property
    def active_task_id(self) -> int | None:
        return self._active_task_id

    @property
    def report(self) -> VerifyReport | None:
        return self._report

    @property
    def issues(self) -> tuple[VerificationIssue, ...]:
        return self._report.issues if self._report is not None else ()

    @property
    def error_message(self) -> str:
        return self._error_message

    def trigger_cancel(self) -> None:
        self._handle_cancel_or_close()

    def cancel_and_close(self) -> None:
        self._close_after_settle = True
        if self._active_task_id is None:
            self._disconnect_controller()
            super().reject()
            return
        self._request_cancel()

    def start_verify(self) -> None:
        if self._active_task_id is not None:
            return
        self._report = None
        self._error_message = ""
        self._state = "verifying"
        self._cancelling = False
        self._progress_label.setText("正在检查仓库完整性...")
        self._progress_bar.setRange(0, 0)
        self._stack.setCurrentIndex(0)
        self._retry_btn.hide()
        self._cancel_or_close_btn.setText("取消检查")
        self._cancel_or_close_btn.setEnabled(True)

        task_id = self._controller.verify_repository(self._repo_id)
        if task_id is None:
            self._show_terminal_error("error", "无法启动完整性检查任务。")
            return
        self._active_task_id = task_id

    def _show_terminal_error(
        self, state: Literal["error", "cancelled"], message: str
    ) -> None:
        self._active_task_id = None
        self._cancelling = False
        self._state = state
        self._error_message = message
        self._error_label.setText(message)
        self._stack.setCurrentIndex(3)
        self._retry_btn.show()
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)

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

    def _on_progress(self, task_id: int, progress: TaskProgress) -> None:
        if task_id != self._active_task_id:
            return
        val, maximum = map_progress_to_bar(progress)
        self._progress_bar.setRange(0, maximum)
        if maximum > 0:
            self._progress_bar.setValue(val)
        if not self._cancelling:
            self._progress_label.setText(format_progress_text(progress))

    def _on_succeeded(self, task_id: int, repo_id: str, report: VerifyReport) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        self._active_task_id = None
        self._cancelling = False
        self._report = report
        if self._close_after_settle:
            self._disconnect_controller()
            super().accept()
            return

        if not report.issues:
            self._state = "passed"
            self._stack.setCurrentIndex(1)
        else:
            self._state = "issues"
            self._issues_summary.setText(f"发现 {len(report.issues)} 项完整性问题：")
            self._table.setRowCount(len(report.issues))
            for row, issue in enumerate(report.issues):
                target = issue.relative_path or (
                    issue.object_hash[:12] if issue.object_hash else "-"
                )
                self._table.setItem(row, 0, QTableWidgetItem(issue.code))
                self._table.setItem(row, 1, QTableWidgetItem(issue.commit_id or "-"))
                self._table.setItem(row, 2, QTableWidgetItem(target))
                self._table.setItem(row, 3, QTableWidgetItem(issue.message))
            self._stack.setCurrentIndex(2)

        self._retry_btn.show()
        self._cancel_or_close_btn.setText("关闭")
        self._cancel_or_close_btn.setEnabled(True)

    def _on_failed(
        self, task_id: int, repo_id: str, _code: str, message: str
    ) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        if self._close_after_settle:
            self._active_task_id = None
            self._disconnect_controller()
            super().reject()
            return
        self._show_terminal_error("error", f"完整性检查失败：{message}")

    def _on_cancelled(self, task_id: int, repo_id: str) -> None:
        if task_id != self._active_task_id or repo_id != self._repo_id:
            return
        if self._close_after_settle:
            self._active_task_id = None
            self._disconnect_controller()
            super().reject()
            return
        self._show_terminal_error("cancelled", "完整性检查已取消。")
