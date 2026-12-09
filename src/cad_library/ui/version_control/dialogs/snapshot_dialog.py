"""Read-only modal dialog displaying the full snapshot file list for a commit."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import SnapshotFile
from cad_library.ui.version_control.controller import VersionControlController

SnapshotDialogState = Literal["loading", "ready", "empty", "error"]


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


class SnapshotDialog(QDialog):
    """Read-only dialog listing all ``SnapshotFile`` paths and sizes for a commit.

    Loads asynchronously via ``VersionControlController.load_snapshot_files`` and
    works even when the project workspace is ``UNAVAILABLE``. Clicking a file row
    emits ``file_selected`` so the right-hand 3D preview panel can display it.
    """

    file_selected = pyqtSignal(str, str, str, str, str)
    # (repo_id, commit_id, version_label, relative_path, status)

    def __init__(
        self,
        controller: VersionControlController,
        repo_id: str,
        commit_id: str,
        version_number: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"V{version_number} 完整快照")
        self.setMinimumSize(560, 400)

        self._controller = controller
        self._repo_id = repo_id
        self._commit_id = commit_id
        self._version_number = version_number
        self._state: SnapshotDialogState = "loading"
        self._files: tuple[SnapshotFile, ...] = ()
        self._error_message: str = ""

        self._build_ui()
        self._connect_controller()
        self.reload()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header_row = QHBoxLayout()
        self._title_label = QLabel(f"V{self._version_number} 完整快照", self)
        self._title_label.setObjectName("P6CardTitle")
        header_row.addWidget(self._title_label)
        header_row.addStretch(1)
        self._count_label = QLabel("正在加载...", self)
        self._count_label.setObjectName("P6Subtitle")
        header_row.addWidget(self._count_label)
        layout.addLayout(header_row)

        self._stack = QStackedWidget(self)

        # Page 0: Loading
        loading_page = QWidget(self._stack)
        loading_layout = QVBoxLayout(loading_page)
        loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_lbl = QLabel("正在加载完整快照...", loading_page)
        loading_lbl.setObjectName("P6Subtitle")
        loading_layout.addWidget(loading_lbl)
        self._stack.addWidget(loading_page)

        # Page 1: File table (relative_path + size)
        self._table = QTableWidget(0, 2, self._stack)
        self._table.setHorizontalHeaderLabels(["相对路径", "大小"])
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        header = self._table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._table.cellClicked.connect(self._on_cell_clicked)
        self._stack.addWidget(self._table)

        # Page 2: Empty snapshot
        empty_page = QWidget(self._stack)
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label = QLabel("此版本无文件", empty_page)
        self._empty_label.setObjectName("P6Subtitle")
        empty_layout.addWidget(self._empty_label)
        self._stack.addWidget(empty_page)

        # Page 3: Error + retry
        error_page = QWidget(self._stack)
        error_layout = QVBoxLayout(error_page)
        error_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        error_layout.setSpacing(8)
        self._error_label = QLabel("", error_page)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        self._error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        error_layout.addWidget(self._error_label)
        self._retry_btn = QPushButton("重试", error_page)
        self._retry_btn.setObjectName("P6NavButton")
        self._retry_btn.clicked.connect(self.reload)
        error_layout.addWidget(self._retry_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        self._stack.addWidget(error_page)

        layout.addWidget(self._stack, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("关闭", self)
        close_btn.setObjectName("P6NavButton")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _connect_controller(self) -> None:
        self._controller.snapshot_loaded.connect(self._on_snapshot_loaded)
        self._controller.snapshot_failed.connect(self._on_snapshot_failed)

    def _disconnect_controller(self) -> None:
        for sig, slot in (
            (self._controller.snapshot_loaded, self._on_snapshot_loaded),
            (self._controller.snapshot_failed, self._on_snapshot_failed),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    @property
    def repo_id(self) -> str:
        return self._repo_id

    @property
    def commit_id(self) -> str:
        return self._commit_id

    @property
    def version_number(self) -> int:
        return self._version_number

    @property
    def state(self) -> SnapshotDialogState:
        return self._state

    @property
    def files(self) -> tuple[SnapshotFile, ...]:
        return self._files

    @property
    def error_message(self) -> str:
        return self._error_message

    @property
    def empty_text(self) -> str:
        return self._empty_label.text()

    def table_rows(self) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for r in range(self._table.rowCount()):
            path_item = self._table.item(r, 0)
            size_item = self._table.item(r, 1)
            rows.append(
                (
                    path_item.text() if path_item is not None else "",
                    size_item.text() if size_item is not None else "",
                )
            )
        return rows

    def select_file_row(self, row: int) -> None:
        self._on_cell_clicked(row, 0)

    def _on_cell_clicked(self, row: int, _column: int) -> None:
        item = self._table.item(row, 0)
        if item is None:
            return
        relative_path = item.text()
        if relative_path:
            self.file_selected.emit(
                self._repo_id,
                self._commit_id,
                f"来源 V{self._version_number}",
                relative_path,
                "UNCHANGED",
            )

    def reload(self) -> None:
        self._state = "loading"
        self._error_message = ""
        self._count_label.setText("正在加载...")
        self._stack.setCurrentIndex(0)
        self._controller.load_snapshot_files(self._repo_id, self._commit_id)

    def _on_snapshot_loaded(
        self, repo_id: str, commit_id: str, files: tuple[SnapshotFile, ...]
    ) -> None:
        if repo_id != self._repo_id or commit_id != self._commit_id:
            return
        ordered = tuple(sorted(files, key=lambda sf: sf.relative_path))
        self._files = ordered
        self._error_message = ""
        self._count_label.setText(f"{len(ordered)} 个文件")

        if not ordered:
            self._state = "empty"
            self._table.setRowCount(0)
            self._stack.setCurrentIndex(2)
            return

        self._state = "ready"
        self._table.setRowCount(len(ordered))
        for row, sf in enumerate(ordered):
            self._table.setItem(row, 0, QTableWidgetItem(sf.relative_path))
            size_item = QTableWidgetItem(_format_size(sf.size_bytes))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self._table.setItem(row, 1, size_item)
        self._stack.setCurrentIndex(1)

    def _on_snapshot_failed(self, repo_id: str, commit_id: str, message: str) -> None:
        if repo_id != self._repo_id or commit_id != self._commit_id:
            return
        self._state = "error"
        self._error_message = message
        self._count_label.setText("加载失败")
        self._error_label.setText(f"无法加载完整快照：{message}")
        self._stack.setCurrentIndex(3)

    def reject(self) -> None:
        self._disconnect_controller()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._disconnect_controller()
        super().closeEvent(event)
