"""Project version management page: header, toolbar, history tree, and preview split."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import CommitDetail, CommitRecord, ProjectRecord
from cad_library.ui.version_control.history_tree import HistoryTreeWidget
from cad_library.ui.version_control.preview_panel import VersionControlPreviewPanel


class ProjectVersionPage(QWidget):
    """P6 project detail and version history page with resizable split layout."""

    refresh_requested = pyqtSignal(str)  # repo_id
    file_types_requested = pyqtSignal(str)  # repo_id
    scan_requested = pyqtSignal(str)  # repo_id
    rebind_requested = pyqtSignal(str)  # repo_id
    compare_requested = pyqtSignal(str)  # repo_id
    verify_requested = pyqtSignal(str)  # repo_id
    commit_expand_requested = pyqtSignal(str, str)  # (repo_id, commit_id)
    commit_retry_requested = pyqtSignal(str, str)  # (repo_id, commit_id)
    snapshot_requested = pyqtSignal(str, str, int)  # (repo_id, commit_id, version_number)
    export_requested = pyqtSignal(str, str, int)  # (repo_id, commit_id, version_number)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project: ProjectRecord | None = None
        self._repo_id: str | None = None
        self._repo_busy: bool = False
        self._commits: list[CommitRecord] = []

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(14)

        # Top project header
        title_row = QHBoxLayout()
        title_row.setSpacing(10)

        self._name_label = QLabel("工程详情", self)
        self._name_label.setObjectName("P6PageTitle")
        title_row.addWidget(self._name_label)

        self._version_badge = QLabel("", self)
        self._version_badge.setObjectName("P6BadgeVersion")
        self._version_badge.hide()
        title_row.addWidget(self._version_badge, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._workspace_badge = QLabel("", self)
        self._workspace_badge.hide()
        title_row.addWidget(self._workspace_badge, alignment=Qt.AlignmentFlag.AlignVCenter)

        title_row.addStretch(1)
        layout.addLayout(title_row)

        self._path_label = QLabel("", self)
        self._path_label.setObjectName("P6Subtitle")
        self._path_label.setWordWrap(True)
        layout.addWidget(self._path_label)

        # Offline warning banner
        self._offline_banner = QFrame(self)
        self._offline_banner.setObjectName("P6OfflineBanner")
        banner_layout = QHBoxLayout(self._offline_banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        self._offline_label = QLabel(
            "工程目录不可用：无法扫描或提交当前工作区变更。请恢复目录访问或重新绑定目录，历史提交仍可正常浏览。",
            self._offline_banner,
        )
        self._offline_label.setObjectName("P6OfflineBannerText")
        self._offline_label.setWordWrap(True)
        banner_layout.addWidget(self._offline_label)
        self._offline_banner.hide()
        layout.addWidget(self._offline_banner)

        # Error banner for project metadata failure
        self._error_row = QFrame(self)
        self._error_row.setObjectName("P6OfflineBanner")
        err_layout = QHBoxLayout(self._error_row)
        err_layout.setContentsMargins(12, 8, 12, 8)
        self._error_label = QLabel("", self._error_row)
        self._error_label.setObjectName("P6ErrorText")
        self._error_label.setWordWrap(True)
        err_layout.addWidget(self._error_label, stretch=1)
        self._retry_btn = QPushButton("重试", self._error_row)
        self._retry_btn.setObjectName("P6NavButton")
        self._retry_btn.clicked.connect(self._on_refresh_clicked)
        err_layout.addWidget(self._retry_btn)
        self._error_row.hide()
        layout.addWidget(self._error_row)

        # Action toolbar (matches p6-ui-mockup.html; deferred P6.2/P6.3 buttons clearly disabled)
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self._scan_btn = QPushButton("扫描变化", self)
        self._scan_btn.setObjectName("P6PrimaryButton")
        self._scan_btn.setEnabled(False)
        self._scan_btn.setToolTip("扫描工程根目录与当前版本的差异")
        self._scan_btn.clicked.connect(self._on_scan_clicked)
        actions_row.addWidget(self._scan_btn)

        self._types_btn = QPushButton("文件类型", self)
        self._types_btn.setObjectName("P6NavButton")
        self._types_btn.setEnabled(False)
        self._types_btn.setToolTip("配置当前工程受管的 CAD 文件类型")
        self._types_btn.clicked.connect(self._on_types_clicked)
        actions_row.addWidget(self._types_btn)

        self._rebind_btn = QPushButton("重新绑定", self)
        self._rebind_btn.setObjectName("P6NavButton")
        self._rebind_btn.setEnabled(False)
        self._rebind_btn.setToolTip("选择新的本地目录并重新绑定当前工程")
        self._rebind_btn.clicked.connect(self._on_rebind_clicked)
        actions_row.addWidget(self._rebind_btn)

        self._compare_btn = QPushButton("比较版本", self)
        self._compare_btn.setObjectName("P6NavButton")
        self._compare_btn.setEnabled(False)
        self._compare_btn.setToolTip("至少需要两个版本才能进行比较")
        self._compare_btn.clicked.connect(self._on_compare_clicked)
        actions_row.addWidget(self._compare_btn)

        self._verify_btn = QPushButton("完整性检查", self)
        self._verify_btn.setObjectName("P6NavButton")
        self._verify_btn.setEnabled(False)
        self._verify_btn.setToolTip("检查当前仓库的提交、快照与对象完整性")
        self._verify_btn.clicked.connect(self._on_verify_clicked)
        actions_row.addWidget(self._verify_btn)

        actions_row.addStretch(1)

        self._refresh_btn = QPushButton("刷新", self)
        self._refresh_btn.setObjectName("P6NavButton")
        self._refresh_btn.clicked.connect(self._on_refresh_clicked)
        actions_row.addWidget(self._refresh_btn)

        layout.addLayout(actions_row)

        # Resizable left/right splitter
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)

        self._history_tree = HistoryTreeWidget(self._splitter)
        self._history_tree.commit_expand_requested.connect(self.commit_expand_requested)
        self._history_tree.commit_retry_requested.connect(self.commit_retry_requested)
        self._history_tree.snapshot_requested.connect(self.snapshot_requested)
        self._history_tree.export_requested.connect(self.export_requested)
        self._history_tree.file_selected.connect(self._on_file_selected)

        self._preview_panel = VersionControlPreviewPanel(self._splitter)

        self._splitter.addWidget(self._history_tree)
        self._splitter.addWidget(self._preview_panel)
        self._splitter.setSizes([640, 400])
        self._splitter.setStretchFactor(0, 3)
        self._splitter.setStretchFactor(1, 2)

        layout.addWidget(self._splitter, stretch=1)

    @property
    def project(self) -> ProjectRecord | None:
        return self._project

    @property
    def history_tree(self) -> HistoryTreeWidget:
        return self._history_tree

    @property
    def preview_panel(self) -> VersionControlPreviewPanel:
        return self._preview_panel

    @property
    def splitter(self) -> QSplitter:
        return self._splitter

    @property
    def is_offline_banner_visible(self) -> bool:
        return not self._offline_banner.isHidden()

    @property
    def is_project_error_visible(self) -> bool:
        return not self._error_row.isHidden()

    @property
    def project_error_text(self) -> str:
        return self._error_label.text()

    def trigger_refresh_retry(self) -> None:
        self._on_refresh_clicked()

    @property
    def is_compare_enabled(self) -> bool:
        return self._compare_btn.isEnabled()

    @property
    def is_rebind_enabled(self) -> bool:
        return self._rebind_btn.isEnabled()

    @property
    def is_verify_enabled(self) -> bool:
        return self._verify_btn.isEnabled()

    @property
    def commits(self) -> list[CommitRecord]:
        return list(self._commits)

    def _on_refresh_clicked(self) -> None:
        if self._repo_id is not None:
            self.refresh_requested.emit(self._repo_id)

    def _on_types_clicked(self) -> None:
        if self._repo_id is not None and self._project is not None and not self._repo_busy:
            self.file_types_requested.emit(self._repo_id)

    def _on_scan_clicked(self) -> None:
        if self._repo_id is not None and self._project is not None and not self._repo_busy:
            self.scan_requested.emit(self._repo_id)

    def _on_rebind_clicked(self) -> None:
        if self._repo_id is not None and self._project is not None and not self._repo_busy:
            self.rebind_requested.emit(self._repo_id)

    def _on_compare_clicked(self) -> None:
        if self._repo_id is not None and len(self._commits) >= 2:
            self.compare_requested.emit(self._repo_id)

    def _on_verify_clicked(self) -> None:
        if self._repo_id is not None and self._project is not None:
            self.verify_requested.emit(self._repo_id)

    def set_repo_busy(self, busy: bool) -> None:
        """Disable same-repo write/scan entry points while an operation runs."""
        self._repo_busy = busy
        can_act = self._project is not None and not busy
        self._scan_btn.setEnabled(can_act)
        self._types_btn.setEnabled(can_act)
        self._rebind_btn.setEnabled(can_act)
        self._verify_btn.setEnabled(self._project is not None)

    def _on_file_selected(
        self,
        repo_id: str,
        source_commit_id: str,
        version_label: str,
        relative_path: str,
        status: str,
    ) -> None:
        self._preview_panel.load_historical_file(
            repo_id, source_commit_id, relative_path, version_label, status
        )

    def show_loading(self, repo_id: str) -> None:
        self._repo_id = repo_id
        self._project = None
        self._name_label.setText("正在加载工程...")
        self._path_label.setText("")
        self._version_badge.hide()
        self._workspace_badge.hide()
        self._offline_banner.hide()
        self._error_row.hide()
        self._repo_busy = False
        self._commits = []
        self._scan_btn.setEnabled(False)
        self._types_btn.setEnabled(False)
        self._rebind_btn.setEnabled(False)
        self._compare_btn.setEnabled(False)
        self._verify_btn.setEnabled(False)
        self._compare_btn.setToolTip("至少需要两个版本才能进行比较")
        self._preview_panel.clear()
        self._history_tree.show_loading()

    def set_project(self, project: ProjectRecord) -> None:
        self._repo_id = project.repo_id
        self._project = project
        self._error_row.hide()

        self._name_label.setText(project.name)
        self._path_label.setText(str(project.root_path))

        self._version_badge.setText(f"当前版本 V{project.version_number}")
        self._version_badge.show()

        is_available = project.workspace_status == "AVAILABLE"
        self._workspace_badge.setText("目录可用" if is_available else "工程目录不可用")
        self._workspace_badge.setObjectName(
            "P6BadgeAvailable" if is_available else "P6BadgeUnavailable"
        )
        style = self._workspace_badge.style()
        if style is not None:
            style.unpolish(self._workspace_badge)
            style.polish(self._workspace_badge)
        self._workspace_badge.show()

        self._offline_banner.setVisible(not is_available)
        self.set_repo_busy(self._repo_busy)
        if not is_available:
            self._scan_btn.setToolTip("工程目录当前标记为不可用，点击可重新验证根目录并尝试扫描")
        else:
            self._scan_btn.setToolTip("扫描当前工程根目录与 HEAD 的文件变化")

    def show_project_error(self, message: str) -> None:
        self._error_label.setText(f"加载工程信息失败：{message}")
        self._error_row.show()

    def set_history(self, repo_id: str, commits: list[CommitRecord]) -> None:
        self._commits = sorted(commits, key=lambda c: c.version_number, reverse=True)
        can_compare = len(self._commits) >= 2
        self._compare_btn.setEnabled(can_compare)
        self._compare_btn.setToolTip(
            "比较任意两个历史版本的文件变化"
            if can_compare
            else "至少需要两个版本才能进行比较"
        )
        self._history_tree.set_commits(repo_id, self._commits)

    def show_history_error(self, message: str) -> None:
        self._commits = []
        self._compare_btn.setEnabled(False)
        self._compare_btn.setToolTip("至少需要两个版本才能进行比较")
        self._history_tree.show_error(message, on_retry=self._on_refresh_clicked)

    def set_commit_loading(self, commit_id: str) -> None:
        self._history_tree.set_commit_loading(commit_id)

    def set_commit_detail(self, commit_id: str, detail: CommitDetail) -> None:
        self._history_tree.set_commit_detail(commit_id, detail)

    def set_commit_error(self, commit_id: str, message: str) -> None:
        self._history_tree.set_commit_error(commit_id, message)
