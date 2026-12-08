"""Windows Explorer-style folder card list for P6 version-controlled projects."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QResizeEvent
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import ProjectRecord
from cad_library.ui.version_control.history_tree import format_timestamp

ProjectListState = Literal["loading", "empty", "error", "ready"]


class _FolderIconWidget(QWidget):
    """Lightweight vector folder icon matching docs/P6/p6-ui-mockup.html."""

    def __init__(self, *, available: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._available = available
        self.setFixedSize(40, 34)

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        base_color = QColor("#efb94b") if self._available else QColor("#c8cfd8")
        shade_color = QColor("#d49828") if self._available else QColor("#9da7b4")

        # Folder top tab
        tab_path = QPainterPath()
        tab_path.addRoundedRect(QRectF(2, 3, 17, 9), 3, 3)
        painter.fillPath(tab_path, base_color)

        # Folder body
        body_path = QPainterPath()
        body_path.addRoundedRect(QRectF(2, 8, 36, 23), 4, 4)
        painter.fillPath(body_path, base_color)

        # Bottom subtle shade strip
        shade_path = QPainterPath()
        shade_path.addRoundedRect(QRectF(2, 27, 36, 4), 2, 2)
        painter.fillPath(shade_path, shade_color)


class _ProjectCard(QFrame):
    """Clickable folder-style card representing one ProjectRecord."""

    clicked = pyqtSignal(str)  # repo_id

    def __init__(self, project: ProjectRecord, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("P6ProjectCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumSize(240, 102)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._project = project

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(14)

        is_available = project.workspace_status == "AVAILABLE"
        icon = _FolderIconWidget(available=is_available, parent=self)
        layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        name_lbl = QLabel(project.name, self)
        name_lbl.setObjectName("P6CardTitle")
        top_row.addWidget(name_lbl, stretch=1)

        ver_lbl = QLabel(f"V{project.version_number}", self)
        ver_lbl.setObjectName("P6BadgeVersion")
        top_row.addWidget(ver_lbl)
        info_col.addLayout(top_row)

        time_lbl = QLabel(
            f"最近提交 {format_timestamp(project.last_commit_at)}", self
        )
        time_lbl.setObjectName("P6CardMeta")
        info_col.addWidget(time_lbl)

        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        status_lbl = QLabel("目录可用" if is_available else "工程目录不可用", self)
        status_lbl.setObjectName(
            "P6BadgeAvailable" if is_available else "P6BadgeUnavailable"
        )
        status_row.addWidget(status_lbl)
        status_row.addStretch(1)
        info_col.addLayout(status_row)

        layout.addLayout(info_col, stretch=1)

    @property
    def project(self) -> ProjectRecord:
        return self._project

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit(self._project.repo_id)
        super().mouseReleaseEvent(event)


class ProjectListPage(QWidget):
    """P6 project list page displaying folder-style project cards and states."""

    project_selected = pyqtSignal(str)  # repo_id
    refresh_requested = pyqtSignal()
    new_project_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state: ProjectListState = "loading"
        self._projects: list[ProjectRecord] = []
        self._cards: dict[str, _ProjectCard] = {}
        self._columns: int = 3
        self._error_message: str = ""

        self._build_ui()
        self.show_loading()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 20)
        layout.setSpacing(14)

        self._title_label = QLabel("工程项目", self)
        self._title_label.setObjectName("P6PageTitle")
        layout.addWidget(self._title_label)

        self._subtitle_label = QLabel("正在加载工程...", self)
        self._subtitle_label.setObjectName("P6Subtitle")
        layout.addWidget(self._subtitle_label)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self._new_project_btn = QPushButton("＋ 新建工程", self)
        self._new_project_btn.setObjectName("P6PrimaryButton")
        self._new_project_btn.setEnabled(True)
        self._new_project_btn.setToolTip("绑定本地 CAD 工程目录并生成 V1 初始提交")
        self._new_project_btn.clicked.connect(self.new_project_requested)
        actions_row.addWidget(self._new_project_btn)

        self._refresh_btn = QPushButton("刷新", self)
        self._refresh_btn.setObjectName("P6NavButton")
        self._refresh_btn.clicked.connect(self.refresh_requested)
        actions_row.addWidget(self._refresh_btn)

        actions_row.addStretch(1)
        layout.addLayout(actions_row)

        self._stack = QStackedWidget(self)

        # Page 0: loading
        loading_page = QWidget(self._stack)
        loading_layout = QVBoxLayout(loading_page)
        loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_lbl = QLabel("正在加载工程列表...", loading_page)
        loading_lbl.setObjectName("P6Subtitle")
        loading_layout.addWidget(loading_lbl)
        self._stack.addWidget(loading_page)

        # Page 1: empty
        empty_page = QWidget(self._stack)
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(8)
        empty_title = QLabel("暂无已绑定的 CAD 工程", empty_page)
        empty_title.setObjectName("P6CardTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_title)
        empty_desc = QLabel(
            "点击上方「＋ 新建工程」绑定本地 CAD 工程目录并生成 V1 初始提交。",
            empty_page,
        )
        empty_desc.setObjectName("P6Subtitle")
        empty_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_desc.setWordWrap(True)
        empty_layout.addWidget(empty_desc)
        self._stack.addWidget(empty_page)

        # Page 2: error
        error_page = QWidget(self._stack)
        error_layout = QVBoxLayout(error_page)
        error_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        error_layout.setSpacing(10)
        self._error_label = QLabel("", error_page)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error_label.setWordWrap(True)
        error_layout.addWidget(self._error_label)
        retry_btn = QPushButton("重试", error_page)
        retry_btn.setObjectName("P6NavButton")
        retry_btn.clicked.connect(self.refresh_requested)
        error_layout.addWidget(retry_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        self._stack.addWidget(error_page)

        # Page 3: folder cards grid
        self._scroll = QScrollArea(self._stack)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._grid_container = QWidget(self._scroll)
        grid_wrapper = QVBoxLayout(self._grid_container)
        grid_wrapper.setContentsMargins(0, 8, 0, 8)
        self._grid_layout = QGridLayout()
        self._grid_layout.setSpacing(14)
        grid_wrapper.addLayout(self._grid_layout)
        grid_wrapper.addStretch(1)
        self._scroll.setWidget(self._grid_container)
        self._stack.addWidget(self._scroll)

        layout.addWidget(self._stack, stretch=1)

    @property
    def state(self) -> ProjectListState:
        return self._state

    @property
    def projects(self) -> list[ProjectRecord]:
        return list(self._projects)

    @property
    def error_message(self) -> str:
        return self._error_message

    def card_repo_ids(self) -> list[str]:
        return list(self._cards.keys())

    def open_project_card(self, repo_id: str) -> None:
        """Programmatically activate a project card by repo_id (for testing/keyboard)."""
        if repo_id in self._cards:
            self.project_selected.emit(repo_id)

    def show_loading(self) -> None:
        self._state = "loading"
        self._error_message = ""
        self._subtitle_label.setText("正在加载工程...")
        self._stack.setCurrentIndex(0)

    def show_error(self, message: str) -> None:
        self._state = "error"
        self._error_message = message
        self._subtitle_label.setText("加载工程列表失败")
        self._error_label.setText(f"加载失败：{message}")
        self._stack.setCurrentIndex(2)

    def set_projects(self, projects: list[ProjectRecord]) -> None:
        self._projects = list(projects)
        self._error_message = ""
        self._subtitle_label.setText(f"{len(self._projects)} 个工程")

        if not self._projects:
            self._clear_grid()
            self._state = "empty"
            self._stack.setCurrentIndex(1)
            return

        self._state = "ready"
        self._rebuild_grid()
        self._stack.setCurrentIndex(3)

    def _clear_grid(self) -> None:
        self._cards.clear()
        while self._grid_layout.count():
            item = self._grid_layout.takeAt(0)
            if item is not None and item.widget() is not None:
                item.widget().deleteLater()

    def _compute_columns(self, width: int) -> int:
        if width <= 0:
            return 3
        return max(1, min(4, width // 280))

    def _rebuild_grid(self) -> None:
        self._clear_grid()
        cols = self._compute_columns(self.width())
        self._columns = cols
        for idx, project in enumerate(self._projects):
            card = _ProjectCard(project, self._grid_container)
            card.clicked.connect(self.project_selected)
            self._cards[project.repo_id] = card
            self._grid_layout.addWidget(card, idx // cols, idx % cols)
        for c in range(cols):
            self._grid_layout.setColumnStretch(c, 1)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._state == "ready" and self._projects:
            new_cols = self._compute_columns(event.size().width())
            if new_cols != self._columns:
                self._rebuild_grid()
