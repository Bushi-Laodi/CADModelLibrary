"""Independent P6 CAD preview placeholder panel (full VTK preview arrives in P6.4)."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

PreviewPanelState = Literal["idle", "selected", "loading", "error"]

_STATUS_TEXT = {
    "ADDED": "新增",
    "MODIFIED": "修改",
    "DELETED": "删除",
    "UNCHANGED": "未变化",
}


class VersionControlPreviewPanel(QWidget):
    """Standalone right-hand preview panel for P6 project version pages.

    Intentionally decoupled from P5 ``ModelPreviewWidget`` so P6 owns its own
    visual layout and lifecycle. In P6.1 this widget acts as a structured
    placeholder that tracks selection, loading, and error states and reserves
    a hook for ``PreviewController`` in P6.4.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state: PreviewPanelState = "idle"
        self._selected_path: str | None = None
        self._source_version_label: str = ""
        self._status_message: str = ""
        self._preview_controller: object | None = None

        self._build_ui()
        self.show_idle()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        frame = QFrame(self)
        frame.setObjectName("P6PreviewPanel")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(12)

        # Header row: title + source version badge + reserved reset button
        header_row = QHBoxLayout()
        header_row.setSpacing(8)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)

        self._title_label = QLabel("三维模型预览", frame)
        self._title_label.setObjectName("P6CardTitle")
        title_col.addWidget(self._title_label)

        self._meta_label = QLabel("", frame)
        self._meta_label.setObjectName("P6CardMeta")
        self._meta_label.setWordWrap(True)
        title_col.addWidget(self._meta_label)

        header_row.addLayout(title_col, stretch=1)

        self._version_badge = QLabel("", frame)
        self._version_badge.setObjectName("P6BadgeVersion")
        self._version_badge.hide()
        header_row.addWidget(self._version_badge, alignment=Qt.AlignmentFlag.AlignTop)

        self._reset_btn = QPushButton("重置视角", frame)
        self._reset_btn.setObjectName("P6NavButton")
        self._reset_btn.setEnabled(False)
        self._reset_btn.setToolTip("历史 CAD 三维渲染与视角控制将在 P6.4 阶段接入")
        header_row.addWidget(self._reset_btn, alignment=Qt.AlignmentFlag.AlignTop)

        layout.addLayout(header_row)

        # Viewport placeholder canvas
        self._canvas = QFrame(frame)
        self._canvas.setObjectName("P6PreviewCanvas")
        canvas_layout = QVBoxLayout(self._canvas)
        canvas_layout.setContentsMargins(24, 32, 24, 32)
        canvas_layout.setSpacing(8)
        canvas_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._headline_label = QLabel("", self._canvas)
        self._headline_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._headline_label.setWordWrap(True)
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        canvas_layout.addWidget(self._headline_label)

        self._detail_label = QLabel("", self._canvas)
        self._detail_label.setObjectName("P6Subtitle")
        self._detail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._detail_label.setWordWrap(True)
        canvas_layout.addWidget(self._detail_label)

        self._hint_label = QLabel("", self._canvas)
        self._hint_label.setObjectName("P6CardMeta")
        self._hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint_label.setWordWrap(True)
        canvas_layout.addWidget(self._hint_label)

        layout.addWidget(self._canvas, stretch=1)
        outer.addWidget(frame)

    @property
    def state(self) -> PreviewPanelState:
        return self._state

    @property
    def selected_path(self) -> str | None:
        return self._selected_path

    @property
    def source_version_label(self) -> str:
        return self._source_version_label

    @property
    def status_message(self) -> str:
        return self._status_message

    def set_preview_controller(self, controller: object | None) -> None:
        """Reserve integration point for P6.4 ``PreviewController``."""
        self._preview_controller = controller

    def show_idle(self) -> None:
        """Display the default state when no historical file is selected."""
        self._state = "idle"
        self._selected_path = None
        self._source_version_label = ""
        self._status_message = "CAD 文件未选择"

        self._meta_label.setText("在左侧提交历史树中展开提交并点击 CAD 文件")
        self._version_badge.hide()
        self._headline_label.setText("CAD 文件未选择")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        self._detail_label.setText("点击历史提交中的 .step / .stp / .stl 文件以查看来源版本信息。")
        self._hint_label.setText("历史 CAD 三维预览暂未接入（P6.4 阶段接入 VTK 渲染）")

    def show_file_selection(
        self,
        relative_path: str,
        version_label: str,
        status: str = "",
    ) -> None:
        """Show selected historical file metadata while P6.4 preview is deferred."""
        self._state = "selected"
        self._selected_path = relative_path
        self._source_version_label = version_label
        status_cn = _STATUS_TEXT.get(status, status)
        self._status_message = f"已选择 {relative_path}（{version_label}）"

        self._meta_label.setText(relative_path)
        self._version_badge.setText(version_label)
        self._version_badge.show()

        self._headline_label.setText(relative_path)
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #204ca5;")
        detail_parts = [f"来源版本：{version_label}"]
        if status_cn:
            detail_parts.append(f"变更类型：{status_cn}")
        self._detail_label.setText(" · ".join(detail_parts))
        self._hint_label.setText("三维模型预览暂未接入，将在 P6.4 阶段接入历史 CAD 解析与 VTK 渲染。")

    def show_loading(self, relative_path: str, version_label: str) -> None:
        """Show loading feedback for an in-flight historical CAD preview request."""
        self._state = "loading"
        self._selected_path = relative_path
        self._source_version_label = version_label
        self._status_message = f"正在加载 {relative_path}（{version_label}）..."

        self._meta_label.setText(relative_path)
        self._version_badge.setText(version_label)
        self._version_badge.show()

        self._headline_label.setText("正在加载历史模型...")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #182535;")
        self._detail_label.setText(f"{relative_path} · {version_label}")
        self._hint_label.setText("请稍候，正在准备预览资源。")

    def show_error(self, message: str) -> None:
        """Show a non-fatal preview error while keeping history browsing usable."""
        self._state = "error"
        self._status_message = message

        self._headline_label.setText("无法加载模型预览")
        self._headline_label.setStyleSheet("font-size: 15px; font-weight: 600; color: #972d37;")
        self._detail_label.setText(message)
        self._hint_label.setText("左侧提交历史树仍可正常浏览。")

    def clear(self) -> None:
        """Reset panel back to idle."""
        self.show_idle()
