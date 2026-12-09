"""Collapsible commit history tree widget aligned with docs/P6/p6-ui-mockup.html."""

from __future__ import annotations

from typing import Literal

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import CommitDetail, CommitRecord, FileChange

CommitCardState = Literal["collapsed", "loading", "loaded", "error"]

_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("ADDED", "新增", "P6PillAdded"),
    ("MODIFIED", "修改", "P6PillModified"),
    ("DELETED", "删除", "P6PillDeleted"),
)

_REMOVAL_REASON_TEXT: dict[str, str] = {
    "TRACKING_DISABLED": "停止跟踪",
    "MISSING_FROM_WORKSPACE": "工作区路径缺失",
}


def format_timestamp(iso_str: str) -> str:
    """Format an ISO 8601 UTC timestamp into a concise display string."""
    cleaned = iso_str.replace("T", " ").rstrip("Z")
    if len(cleaned) >= 16:
        return cleaned[:16]
    return cleaned


class _CommitCard(QFrame):
    """Single collapsible commit node inside ``HistoryTreeWidget``."""

    expand_toggled = pyqtSignal(str, bool)  # (commit_id, expanded)
    retry_clicked = pyqtSignal(str)  # commit_id
    snapshot_clicked = pyqtSignal(str, int)  # (commit_id, version_number)
    export_clicked = pyqtSignal(str, int)  # (commit_id, version_number)
    file_clicked = pyqtSignal(str, str, str, str)
    # (source_commit_id, version_label, relative_path, status)

    def __init__(self, commit: CommitRecord, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("P6CommitCard")
        self._commit = commit
        self._expanded = False
        self._state: CommitCardState = "collapsed"
        self._detail: CommitDetail | None = None
        self._group_names: list[str] = []
        self._error_message: str = ""
        self._trees: list[QTreeWidget] = []

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header clickable container
        self._header_btn = QPushButton(self)
        self._header_btn.setObjectName("P6CommitHeader")
        self._header_btn.setProperty("expanded", False)
        self._header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._header_btn.clicked.connect(self._on_header_clicked)
        self._header_btn.setMinimumHeight(58)

        header_layout = QHBoxLayout(self._header_btn)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(10)

        self._chevron = QLabel("›", self._header_btn)
        self._chevron.setFixedWidth(16)
        self._chevron.setStyleSheet("font-size: 16px; color: #56677a; font-weight: 700;")
        header_layout.addWidget(self._chevron, alignment=Qt.AlignmentFlag.AlignTop)

        version_lbl = QLabel(f"V{self._commit.version_number}", self._header_btn)
        version_lbl.setFixedWidth(40)
        version_lbl.setStyleSheet("color: #204ca5; font-weight: 700; font-size: 13px;")
        header_layout.addWidget(version_lbl, alignment=Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        msg_lbl = QLabel(self._commit.message, self._header_btn)
        msg_lbl.setWordWrap(True)
        msg_lbl.setStyleSheet("color: #182535; font-weight: 600; font-size: 13px;")
        text_col.addWidget(msg_lbl)

        time_lbl = QLabel(format_timestamp(self._commit.created_at), self._header_btn)
        time_lbl.setStyleSheet("color: #56677a; font-size: 11px;")
        text_col.addWidget(time_lbl)
        header_layout.addLayout(text_col, stretch=1)

        counts_row = QHBoxLayout()
        counts_row.setSpacing(6)
        counts_data = (
            (self._commit.changes.added, "新增", "P6PillAdded"),
            (self._commit.changes.modified, "修改", "P6PillModified"),
            (self._commit.changes.deleted, "删除", "P6PillDeleted"),
        )
        for count, label, obj_name in counts_data:
            if count > 0:
                pill = QLabel(f"{label} {count}", self._header_btn)
                pill.setObjectName(obj_name)
                counts_row.addWidget(pill)
        header_layout.addLayout(counts_row)

        layout.addWidget(self._header_btn)

        # Collapsible body container
        self._body = QWidget(self)
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(38, 6, 16, 14)
        self._body_layout.setSpacing(8)
        self._body.hide()
        layout.addWidget(self._body)

    @property
    def commit(self) -> CommitRecord:
        return self._commit

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    @property
    def state(self) -> CommitCardState:
        return self._state

    @property
    def group_names(self) -> list[str]:
        return list(self._group_names)

    @property
    def error_message(self) -> str:
        return self._error_message

    @property
    def detail(self) -> CommitDetail | None:
        return self._detail

    def _on_header_clicked(self) -> None:
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self._chevron.setText("⌄" if expanded else "›")
        self._header_btn.setProperty("expanded", expanded)
        style = self._header_btn.style()
        if style is not None:
            style.unpolish(self._header_btn)
            style.polish(self._header_btn)
        self._body.setVisible(expanded)
        if not expanded and self._detail is None and self._state != "error":
            self._state = "collapsed"
        self.expand_toggled.emit(self._commit.commit_id, expanded)

    def _clear_body(self) -> None:
        self._trees.clear()
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                sub_layout = item.layout()
                while sub_layout.count():
                    sub_item = sub_layout.takeAt(0)
                    if sub_item is not None and sub_item.widget() is not None:
                        sub_item.widget().deleteLater()

    def show_loading(self) -> None:
        self._state = "loading"
        self._error_message = ""
        self._clear_body()
        lbl = QLabel("正在加载提交变更明细...", self._body)
        lbl.setObjectName("P6Subtitle")
        self._body_layout.addWidget(lbl)

    def show_error(self, message: str) -> None:
        self._state = "error"
        self._error_message = message
        self._clear_body()

        err_row = QHBoxLayout()
        err_row.setSpacing(10)
        err_lbl = QLabel(f"加载失败：{message}", self._body)
        err_lbl.setObjectName("P6ErrorText")
        err_lbl.setWordWrap(True)
        err_row.addWidget(err_lbl, stretch=1)

        retry_btn = QPushButton("重试", self._body)
        retry_btn.setObjectName("P6NavButton")
        retry_btn.clicked.connect(lambda: self.retry_clicked.emit(self._commit.commit_id))
        err_row.addWidget(retry_btn)

        container = QWidget(self._body)
        container.setLayout(err_row)
        self._body_layout.addWidget(container)

    def show_detail(self, detail: CommitDetail) -> None:
        self._detail = detail
        self._state = "loaded"
        self._error_message = ""
        self._group_names = []
        self._clear_body()

        if not detail.file_changes:
            empty_lbl = QLabel("本次提交没有文件变更", self._body)
            empty_lbl.setObjectName("P6Subtitle")
            self._body_layout.addWidget(empty_lbl)
        else:
            by_status: dict[str, list[FileChange]] = {"ADDED": [], "MODIFIED": [], "DELETED": []}
            for change in detail.file_changes:
                if change.status in by_status:
                    by_status[change.status].append(change)

            for status_key, label_cn, pill_name in _GROUPS:
                items = by_status[status_key]
                if not items:
                    continue
                self._group_names.append(label_cn)

                group_header = QLabel(f"{label_cn} · {len(items)} 个文件", self._body)
                group_header.setObjectName(pill_name)
                group_header.setSizePolicy(
                    QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
                )
                self._body_layout.addWidget(group_header)

                tree = self._build_file_tree(items)
                self._trees.append(tree)
                self._body_layout.addWidget(tree)

        # Per-commit action row: snapshot browser enabled in P6.3; export deferred.
        actions = QHBoxLayout()
        actions.setSpacing(8)
        snapshot_btn = QPushButton("浏览完整快照", self._body)
        snapshot_btn.setObjectName("P6NavButton")
        snapshot_btn.setEnabled(True)
        snapshot_btn.setToolTip("查看此版本的全部受管文件")
        snapshot_btn.clicked.connect(
            lambda: self.snapshot_clicked.emit(
                self._commit.commit_id, self._commit.version_number
            )
        )
        actions.addWidget(snapshot_btn)

        export_btn = QPushButton("导出此版本", self._body)
        export_btn.setObjectName("P6NavButton")
        export_btn.setEnabled(True)
        export_btn.setToolTip("将此版本的完整快照导出到新目录")
        export_btn.clicked.connect(
            lambda: self.export_clicked.emit(
                self._commit.commit_id, self._commit.version_number
            )
        )
        actions.addWidget(export_btn)
        actions.addStretch(1)

        actions_widget = QWidget(self._body)
        actions_widget.setLayout(actions)
        self._body_layout.addWidget(actions_widget)

    def _build_file_tree(self, changes: list[FileChange]) -> QTreeWidget:
        tree = QTreeWidget(self._body)
        tree.setObjectName("P6ChangeTree")
        tree.setHeaderHidden(True)
        tree.setRootIsDecorated(True)
        tree.setIndentation(16)
        tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        folder_nodes: dict[tuple[str, ...], QTreeWidgetItem] = {}
        row_count = 0

        for change in sorted(changes, key=lambda c: c.relative_path):
            parts = change.relative_path.split("/")
            parent_item: QTreeWidgetItem | None = None
            for depth in range(len(parts) - 1):
                key = tuple(parts[: depth + 1])
                folder_item = folder_nodes.get(key)
                if folder_item is None:
                    folder_item = QTreeWidgetItem([f"📁 {parts[depth]}"])
                    folder_item.setData(0, Qt.ItemDataRole.UserRole, None)
                    if parent_item is None:
                        tree.addTopLevelItem(folder_item)
                    else:
                        parent_item.addChild(folder_item)
                    folder_item.setExpanded(True)
                    folder_nodes[key] = folder_item
                    row_count += 1
                parent_item = folder_item

            file_name = parts[-1]
            if change.status == "DELETED" and change.removal_reason is not None:
                reason_cn = _REMOVAL_REASON_TEXT.get(
                    change.removal_reason, change.removal_reason
                )
                display_text = f"📄 {file_name}  [{reason_cn}]"
            else:
                display_text = f"📄 {file_name}"

            file_item = QTreeWidgetItem([display_text])
            file_item.setData(
                0,
                Qt.ItemDataRole.UserRole,
                (change.relative_path, change.status),
            )
            if parent_item is None:
                tree.addTopLevelItem(file_item)
            else:
                parent_item.addChild(file_item)
            row_count += 1

        tree.setFixedHeight(max(34, row_count * 26 + 12))
        tree.itemClicked.connect(self._on_tree_item_clicked)
        return tree

    def _on_tree_item_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        payload = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        relative_path, status = payload
        if status == "DELETED" and self._commit.parent_commit_id is not None:
            source_commit_id = self._commit.parent_commit_id
            version_label = f"来源 V{max(1, self._commit.version_number - 1)}"
        else:
            source_commit_id = self._commit.commit_id
            version_label = f"来源 V{self._commit.version_number}"
        self.file_clicked.emit(source_commit_id, version_label, relative_path, status)

    def file_paths_in_trees(self) -> list[str]:
        """Return all file relative paths currently displayed across group trees."""
        paths: list[str] = []

        def _walk(node: QTreeWidgetItem) -> None:
            payload = node.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(payload, tuple) and len(payload) == 2:
                paths.append(str(payload[0]))
            for idx in range(node.childCount()):
                child = node.child(idx)
                if child is not None:
                    _walk(child)

        for tree in self._trees:
            for idx in range(tree.topLevelItemCount()):
                top = tree.topLevelItem(idx)
                if top is not None:
                    _walk(top)
        return paths


class HistoryTreeWidget(QWidget):
    """Scrollable list of collapsible commits with lazy-loaded change trees."""

    commit_expand_requested = pyqtSignal(str, str)  # (repo_id, commit_id)
    commit_retry_requested = pyqtSignal(str, str)  # (repo_id, commit_id)
    snapshot_requested = pyqtSignal(str, str, int)  # (repo_id, commit_id, version_number)
    export_requested = pyqtSignal(str, str, int)  # (repo_id, commit_id, version_number)
    file_selected = pyqtSignal(str, str, str, str, str)
    # (repo_id, source_commit_id, version_label, relative_path, status)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._repo_id: str | None = None
        self._cards: dict[str, _CommitCard] = {}
        self._ordered_commit_ids: list[str] = []

        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        container = QFrame(self)
        container.setObjectName("P6HistoryContainer")
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        header = QFrame(container)
        header.setObjectName("P6HistoryHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 10, 16, 10)

        title = QLabel("提交历史", header)
        title.setStyleSheet("font-weight: 700; color: #182535;")
        header_layout.addWidget(title)
        header_layout.addStretch(1)

        self._count_label = QLabel("0 次提交 · 最新在前", header)
        self._count_label.setObjectName("P6Subtitle")
        header_layout.addWidget(self._count_label)

        container_layout.addWidget(header)

        self._scroll = QScrollArea(container)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._content = QWidget(self._scroll)
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(0)
        self._content_layout.addStretch(1)
        self._scroll.setWidget(self._content)

        container_layout.addWidget(self._scroll, stretch=1)
        outer.addWidget(container)

    def _clear_cards(self) -> None:
        self._cards.clear()
        self._ordered_commit_ids.clear()
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            if item is not None and item.widget() is not None:
                item.widget().deleteLater()

    def show_loading(self) -> None:
        self._clear_cards()
        self._count_label.setText("正在加载...")
        lbl = QLabel("正在加载提交历史...", self._content)
        lbl.setObjectName("P6Subtitle")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setContentsMargins(16, 32, 16, 32)
        self._content_layout.addWidget(lbl)
        self._content_layout.addStretch(1)

    def show_error(self, message: str, on_retry: object | None = None) -> None:
        self._clear_cards()
        self._count_label.setText("加载失败")
        wrapper = QWidget(self._content)
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(24, 32, 24, 32)
        layout.setSpacing(10)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        err_lbl = QLabel(f"无法加载提交历史：{message}", wrapper)
        err_lbl.setObjectName("P6ErrorText")
        err_lbl.setWordWrap(True)
        err_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(err_lbl)

        if callable(on_retry):
            btn = QPushButton("重试", wrapper)
            btn.setObjectName("P6NavButton")
            btn.clicked.connect(on_retry)
            layout.addWidget(btn, alignment=Qt.AlignmentFlag.AlignCenter)

        self._content_layout.addWidget(wrapper)
        self._content_layout.addStretch(1)

    def set_commits(self, repo_id: str, commits: list[CommitRecord]) -> None:
        """Populate commits sorted descending by version_number."""
        self._repo_id = repo_id
        self._clear_cards()
        ordered = sorted(commits, key=lambda c: c.version_number, reverse=True)
        self._count_label.setText(f"{len(ordered)} 次提交 · 最新在前")

        if not ordered:
            empty_lbl = QLabel("暂无提交历史", self._content)
            empty_lbl.setObjectName("P6Subtitle")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setContentsMargins(16, 32, 16, 32)
            self._content_layout.addWidget(empty_lbl)
            self._content_layout.addStretch(1)
            return

        for commit in ordered:
            card = _CommitCard(commit, self._content)
            card.expand_toggled.connect(self._on_card_expand_toggled)
            card.retry_clicked.connect(self._on_card_retry_clicked)
            card.snapshot_clicked.connect(self._on_card_snapshot_clicked)
            card.export_clicked.connect(self._on_card_export_clicked)
            card.file_clicked.connect(self._on_card_file_clicked)
            self._cards[commit.commit_id] = card
            self._ordered_commit_ids.append(commit.commit_id)
            self._content_layout.addWidget(card)

        self._content_layout.addStretch(1)

    def _on_card_expand_toggled(self, commit_id: str, expanded: bool) -> None:
        if not expanded or self._repo_id is None:
            return
        card = self._cards.get(commit_id)
        if card is not None and card.detail is None:
            self.commit_expand_requested.emit(self._repo_id, commit_id)

    def _on_card_retry_clicked(self, commit_id: str) -> None:
        if self._repo_id is not None:
            self.commit_retry_requested.emit(self._repo_id, commit_id)

    def _on_card_snapshot_clicked(self, commit_id: str, version_number: int) -> None:
        if self._repo_id is not None:
            self.snapshot_requested.emit(self._repo_id, commit_id, version_number)

    def _on_card_export_clicked(self, commit_id: str, version_number: int) -> None:
        if self._repo_id is not None:
            self.export_requested.emit(self._repo_id, commit_id, version_number)

    def _on_card_file_clicked(
        self,
        source_commit_id: str,
        version_label: str,
        relative_path: str,
        status: str,
    ) -> None:
        if self._repo_id is not None:
            self.file_selected.emit(
                self._repo_id, source_commit_id, version_label, relative_path, status
            )

    # ------------------------------------------------------------ Public helpers

    @property
    def repo_id(self) -> str | None:
        return self._repo_id

    def commit_ids(self) -> list[str]:
        return list(self._ordered_commit_ids)

    def commit_versions(self) -> list[int]:
        return [self._cards[cid].commit.version_number for cid in self._ordered_commit_ids]

    def set_expanded(self, commit_id: str, expanded: bool) -> None:
        card = self._cards.get(commit_id)
        if card is not None:
            card.set_expanded(expanded)

    def is_expanded(self, commit_id: str) -> bool:
        card = self._cards.get(commit_id)
        return card.is_expanded if card is not None else False

    def set_commit_loading(self, commit_id: str) -> None:
        card = self._cards.get(commit_id)
        if card is not None:
            card.show_loading()

    def set_commit_detail(self, commit_id: str, detail: CommitDetail) -> None:
        card = self._cards.get(commit_id)
        if card is not None:
            card.show_detail(detail)

    def set_commit_error(self, commit_id: str, message: str) -> None:
        card = self._cards.get(commit_id)
        if card is not None:
            card.show_error(message)

    def retry_commit(self, commit_id: str) -> None:
        if self._repo_id is not None and commit_id in self._cards:
            self.commit_retry_requested.emit(self._repo_id, commit_id)

    def request_snapshot(self, commit_id: str) -> None:
        card = self._cards.get(commit_id)
        if self._repo_id is not None and card is not None:
            self.snapshot_requested.emit(
                self._repo_id, commit_id, card.commit.version_number
            )

    def request_export(self, commit_id: str) -> None:
        card = self._cards.get(commit_id)
        if self._repo_id is not None and card is not None:
            self.export_requested.emit(
                self._repo_id, commit_id, card.commit.version_number
            )

    def commit_state(self, commit_id: str) -> CommitCardState | None:
        card = self._cards.get(commit_id)
        return card.state if card is not None else None

    def group_names_for_commit(self, commit_id: str) -> list[str]:
        card = self._cards.get(commit_id)
        return card.group_names if card is not None else []

    def file_paths_for_commit(self, commit_id: str) -> list[str]:
        card = self._cards.get(commit_id)
        return card.file_paths_in_trees() if card is not None else []

    def card_body_text(self, commit_id: str) -> str:
        """Return visible label texts inside an expanded commit body (for testing)."""
        card = self._cards.get(commit_id)
        if card is None:
            return ""
        labels = card._body.findChildren(QLabel)
        return "\n".join(lbl.text() for lbl in labels)
