"""Main desktop window coordinating ModelServicePort, Preview, and ThumbnailWorkflow."""

from __future__ import annotations

import logging
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from PyQt6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QCloseEvent, QColor, QGuiApplication, QIcon, QPixmap, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import (
    Category,
    ModelFormat,
    ModelMetadata,
    ModelRecord,
    ModelServicePort,
    SearchQuery,
    VersionControlPort,
)
from cad_library.exceptions import CadLibraryError, DuplicateModelError
from cad_library.ui.dialogs import ModelMetadataDialog
from cad_library.ui.thumbnail_workflow import ThumbnailWorkflow
from cad_library.ui.version_control.workspace import VersionControlWorkspace
from cad_library.ui.widgets.model_preview import ModelPreviewWidget

logger = logging.getLogger(__name__)

_THUMB_ICON_SIZE = 48
_ALL_CATEGORIES_KEY = ("all", None)
_UNCATEGORIZED_KEY = ("uncategorized", None)


class _ServiceBridge(QObject):
    """Decoupled bridge delivering background ModelServicePort results to GUI."""

    completed = pyqtSignal(int, int, str, object, object, object)
    # (delivery_id, job_id, kind, context, result, error)


class _ServiceTask(QRunnable):
    """Background worker executing a single ModelServicePort operation."""

    def __init__(
        self,
        job_id: int,
        kind: str,
        context: object,
        fn: Callable[[], Any],
        bridge_ref: weakref.ReferenceType[_ServiceBridge],
        accounting_lock: threading.Lock,
        active_jobs: dict[int, str],
        pending_deliveries: set[int],
        next_delivery_id_fn: Callable[[], int],
    ) -> None:
        super().__init__()
        self._job_id = job_id
        self._kind = kind
        self._context = context
        self._fn = fn
        self._bridge_ref = bridge_ref
        self._accounting_lock = accounting_lock
        self._active_jobs = active_jobs
        self._pending_deliveries = pending_deliveries
        self._next_delivery_id_fn = next_delivery_id_fn

    def run(self) -> None:
        result: Any = None
        error: Exception | None = None
        try:
            try:
                result = self._fn()
            except Exception as exc:
                error = exc
                if not isinstance(exc, CadLibraryError):
                    logger.exception("Unexpected error in service job %s", self._kind)

            bridge = self._bridge_ref()
            if bridge is None:
                return

            with self._accounting_lock:
                delivery_id = self._next_delivery_id_fn()
                self._pending_deliveries.add(delivery_id)
            try:
                bridge.completed.emit(
                    delivery_id, self._job_id, self._kind, self._context, result, error
                )
            except RuntimeError:
                with self._accounting_lock:
                    self._pending_deliveries.discard(delivery_id)
        finally:
            result = None
            with self._accounting_lock:
                self._active_jobs.pop(self._job_id, None)


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _make_placeholder_icon() -> QIcon:
    pixmap = QPixmap(_THUMB_ICON_SIZE, _THUMB_ICON_SIZE)
    pixmap.fill(QColor(55, 58, 66))
    return QIcon(pixmap)


class MainWindow(QMainWindow):
    """Main desktop window for CADModelLibrary.

    Constructed by ``app.py`` on the GUI thread with injected service, preview,
    and thumbnail workflow. Takes Qt parent/layout ownership of ``preview`` and
    ``thumbnail_workflow`` without recreating any core objects.
    """

    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: ModelServicePort,
        preview: ModelPreviewWidget,
        thumbnail_workflow: ThumbnailWorkflow,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("CADModelLibrary")
        self.resize(1200, 760)

        self._service = service
        self._preview = preview
        self._thumbnail_workflow = thumbnail_workflow
        self._thumbnail_workflow.setParent(self)

        self._categories: list[Category] = []
        self._models_by_id: dict[int, ModelRecord] = {}
        self._selected_model_id: int | None = None
        self._category_filter: tuple[str, int | None] = _ALL_CATEGORIES_KEY
        self._last_error: str = ""

        self._selection_seq: int = 0
        self._list_seq: int = 0
        self._categories_seq: int = 0
        self._initial_load_started: bool = False

        self._is_closing: bool = False
        self._shutdown_completed: bool = False
        self._shutdown_emitted: bool = False
        self._preview_shutdown_done: bool = False
        self._workflow_shutdown_done: bool = False
        self._vc_shutdown_done: bool = False
        self._active_module: Literal["library", "version_control"] = "library"

        self._accounting_lock = threading.Lock()
        self._next_id: int = 0
        self._active_jobs: dict[int, str] = {}
        self._pending_deliveries: set[int] = set()

        self._service_pool = QThreadPool(self)
        self._service_pool.setMaxThreadCount(4)

        self._bridge = _ServiceBridge(self)
        self._bridge.completed.connect(
            self._on_service_completed, Qt.ConnectionType.QueuedConnection
        )

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(20)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)

        self._placeholder_icon = _make_placeholder_icon()

        self._build_ui()
        self._connect_components()

    def _alloc_id_locked(self) -> int:
        self._next_id += 1
        return self._next_id

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown_completed

    @property
    def selected_model_id(self) -> int | None:
        return self._selected_model_id

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def model_records(self) -> list[ModelRecord]:
        return list(self._models_by_id.values())

    @property
    def categories(self) -> list[Category]:
        return list(self._categories)

    @property
    def active_module(self) -> Literal["library", "version_control"]:
        return self._active_module

    @property
    def version_control_workspace(self) -> VersionControlWorkspace:
        return self._vc_workspace

    def set_version_control_service(self, service: VersionControlPort) -> None:
        """Replace the P6 VersionControlPort backing the version control page."""
        if self._is_closing or self._shutdown_completed:
            return
        if service is None:  # type: ignore[comparison-overlap]
            self.set_version_control_unavailable("工程版本管理服务未提供，无法启用。")
            return
        old_workspace = self._vc_workspace
        new_workspace = VersionControlWorkspace(service, self._module_stack)
        self._module_stack.removeWidget(old_workspace)
        self._module_stack.addWidget(new_workspace)
        self._vc_workspace = new_workspace
        if old_workspace.is_shutdown:
            old_workspace.deleteLater()
        else:
            old_workspace.shutdown_finished.connect(old_workspace.deleteLater)
            old_workspace.begin_shutdown()
        if self._active_module == "version_control":
            self._module_stack.setCurrentWidget(self._vc_workspace)
            self._vc_workspace.ensure_loaded()

    def set_version_control_unavailable(self, reason: str) -> None:
        """Degrade P6 version control to an explicit unavailable state without mock fallback."""
        if self._is_closing or self._shutdown_completed:
            return
        self._vc_workspace.show_unavailable(reason)

    def show_module(self, module: Literal["library", "version_control"]) -> None:
        """Switch between P5 model library and P6 project version control."""
        if self._is_closing or self._shutdown_completed:
            return
        self._active_module = module
        is_library = module == "library"
        self._nav_library_btn.setChecked(is_library)
        self._nav_vc_btn.setChecked(not is_library)
        self._toolbar.setVisible(is_library)
        if is_library:
            self._module_stack.setCurrentWidget(self._library_page)
        else:
            self._module_stack.setCurrentWidget(self._vc_workspace)
            self._vc_workspace.ensure_loaded()

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self) -> None:
        self._toolbar = QToolBar("主工具栏", self)
        self._toolbar.setMovable(False)
        self.addToolBar(self._toolbar)

        self._action_import = QAction("导入", self)
        self._action_edit = QAction("编辑", self)
        self._action_delete = QAction("删除", self)
        self._action_export = QAction("导出", self)
        self._action_refresh = QAction("刷新", self)
        self._action_reset_cam = QAction("重置视角", self)
        self._action_exit = QAction("退出", self)

        self._action_import.triggered.connect(self._on_import_clicked)
        self._action_edit.triggered.connect(self._on_edit_clicked)
        self._action_delete.triggered.connect(self._on_delete_clicked)
        self._action_export.triggered.connect(self._on_export_clicked)
        self._action_refresh.triggered.connect(self.refresh_all)
        self._action_reset_cam.triggered.connect(self._preview.reset_camera)
        self._action_exit.triggered.connect(self.close)

        for action in (
            self._action_import,
            self._action_edit,
            self._action_delete,
            self._action_export,
            self._action_refresh,
            self._action_reset_cam,
        ):
            self._toolbar.addAction(action)

        self._toolbar.addSeparator()

        self._search_input = QLineEdit(self)
        self._search_input.setPlaceholderText("搜索名称或描述...")
        self._search_input.setMaximumWidth(220)
        self._search_input.returnPressed.connect(self.refresh_models)
        self._toolbar.addWidget(self._search_input)

        self._format_combo = QComboBox(self)
        self._format_combo.addItem("全部格式", None)
        self._format_combo.addItem("STEP", "step")
        self._format_combo.addItem("STL", "stl")
        self._format_combo.currentIndexChanged.connect(self.refresh_models)
        self._toolbar.addWidget(self._format_combo)

        self._tag_input = QLineEdit(self)
        self._tag_input.setPlaceholderText("标签筛选 (逗号分隔)")
        self._tag_input.setMaximumWidth(180)
        self._tag_input.returnPressed.connect(self.refresh_models)
        self._toolbar.addWidget(self._tag_input)

        self._search_btn = QPushButton("搜索", self)
        self._search_btn.clicked.connect(self.refresh_models)
        self._toolbar.addWidget(self._search_btn)

        self._toolbar.addSeparator()
        self._toolbar.addAction(self._action_exit)

        # Left pane: categories
        left_panel = QWidget(self)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(4, 4, 4, 4)
        left_layout.addWidget(QLabel("分类", left_panel))

        self._category_list = QListWidget(left_panel)
        self._category_list.currentItemChanged.connect(self._on_category_changed)
        left_layout.addWidget(self._category_list, stretch=1)

        self._new_category_btn = QPushButton("新建分类", left_panel)
        self._new_category_btn.clicked.connect(self._on_new_category_clicked)
        left_layout.addWidget(self._new_category_btn)

        # Middle pane: model table
        middle_panel = QWidget(self)
        middle_layout = QVBoxLayout(middle_panel)
        middle_layout.setContentsMargins(4, 4, 4, 4)
        middle_layout.addWidget(QLabel("模型列表", middle_panel))

        self._model_table = QTableWidget(0, 5, middle_panel)
        self._model_table.setHorizontalHeaderLabels(["缩略图", "名称", "格式", "大小", "标签"])
        self._model_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._model_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._model_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._model_table.setIconSize(QSize(_THUMB_ICON_SIZE, _THUMB_ICON_SIZE))
        self._model_table.verticalHeader().setDefaultSectionSize(_THUMB_ICON_SIZE + 8)
        self._model_table.verticalHeader().setVisible(False)
        header = self._model_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self._model_table.itemSelectionChanged.connect(self._on_table_selection_changed)
        middle_layout.addWidget(self._model_table, stretch=1)

        # Right pane: embedded preview widget
        right_panel = QWidget(self)
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(4, 4, 4, 4)
        right_layout.addWidget(QLabel("三维预览", right_panel))
        self._preview.setParent(right_panel)
        right_layout.addWidget(self._preview, stretch=1)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.addWidget(left_panel)
        splitter.addWidget(middle_panel)
        splitter.addWidget(right_panel)
        splitter.setSizes([180, 500, 520])
        self._library_page = splitter

        # Application shell: top module navigation + independent P5/P6 pages
        central = QWidget(self)
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)

        self._module_nav = QFrame(central)
        self._module_nav.setStyleSheet(
            "QFrame { background-color: #f2f5fa; border-bottom: 1px solid #d7e1ed; }"
            "QPushButton { background: transparent; border: 1px solid transparent;"
            " border-radius: 6px; padding: 6px 14px; color: #314459; font-weight: 600; }"
            "QPushButton:hover { background-color: #e6effc; color: #182535; }"
            "QPushButton:checked { background-color: #2356bf; color: #ffffff; }"
        )
        nav_layout = QHBoxLayout(self._module_nav)
        nav_layout.setContentsMargins(14, 7, 14, 7)
        nav_layout.setSpacing(8)

        brand_badge = QLabel("CL", self._module_nav)
        brand_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_badge.setFixedSize(26, 26)
        brand_badge.setStyleSheet(
            "background-color: #2356bf; color: #ffffff; border-radius: 6px;"
            " font-weight: 700; font-size: 11px;"
        )
        nav_layout.addWidget(brand_badge)

        brand_title = QLabel("CADModelLibrary", self._module_nav)
        brand_title.setStyleSheet("color: #182535; font-weight: 700; margin-right: 12px;")
        nav_layout.addWidget(brand_title)

        self._nav_library_btn = QPushButton("模型库", self._module_nav)
        self._nav_library_btn.setCheckable(True)
        self._nav_library_btn.setChecked(True)
        self._nav_library_btn.clicked.connect(lambda: self.show_module("library"))
        nav_layout.addWidget(self._nav_library_btn)

        self._nav_vc_btn = QPushButton("工程版本管理", self._module_nav)
        self._nav_vc_btn.setCheckable(True)
        self._nav_vc_btn.setChecked(False)
        self._nav_vc_btn.clicked.connect(lambda: self.show_module("version_control"))
        nav_layout.addWidget(self._nav_vc_btn)

        nav_layout.addStretch(1)
        central_layout.addWidget(self._module_nav)

        self._module_stack = QStackedWidget(central)
        if QGuiApplication.platformName() == "windows":
            # Create the destination HWND before reparenting the native VTK subtree.
            # Without it, the library page's HWND can remain under central and cover the navigation.
            self._module_stack.winId()
        self._vc_workspace = VersionControlWorkspace(None, self._module_stack)
        self._module_stack.addWidget(self._library_page)
        self._module_stack.addWidget(self._vc_workspace)
        self._module_stack.setCurrentWidget(self._library_page)
        central_layout.addWidget(self._module_stack, stretch=1)

        self.setCentralWidget(central)

        self.statusBar().showMessage("就绪")
        self._populate_category_list([])

    def _connect_components(self) -> None:
        self._preview.load_finished.connect(self._on_preview_load_finished)
        self._preview.load_failed.connect(self._on_preview_load_failed)
        self._preview.status_changed.connect(self._on_preview_status_changed)

        self._thumbnail_workflow.finished.connect(self._on_thumbnail_finished)
        self._thumbnail_workflow.failed.connect(self._on_thumbnail_failed)
        self._thumbnail_workflow.cancelled.connect(self._on_thumbnail_cancelled)

    # ------------------------------------------------------------------ Queries

    def build_search_query(self) -> tuple[SearchQuery, bool]:
        """Build the current SearchQuery and whether client-side uncategorized filter applies."""
        keyword = self._search_input.text().strip()
        fmt: ModelFormat | None = self._format_combo.currentData()
        raw_tags = [t.strip() for t in self._tag_input.text().split(",")]
        tags = tuple(dict.fromkeys(t for t in raw_tags if t))

        mode, cat_id = self._category_filter
        uncategorized_only = mode == "uncategorized"
        query_cat_id = cat_id if mode == "category" else None
        return (
            SearchQuery(
                keyword=keyword,
                category_id=query_cat_id,
                tags=tags,
                format=fmt,
            ),
            uncategorized_only,
        )

    def set_search_filters(
        self,
        *,
        keyword: str | None = None,
        fmt: ModelFormat | None = None,
        tags: tuple[str, ...] | None = None,
    ) -> None:
        """Programmatically update search bar controls without double-firing queries."""
        if keyword is not None:
            self._search_input.setText(keyword)
        idx = self._format_combo.findData(fmt)
        if idx >= 0:
            self._format_combo.blockSignals(True)
            self._format_combo.setCurrentIndex(idx)
            self._format_combo.blockSignals(False)
        if tags is not None:
            self._tag_input.setText(", ".join(tags))

    def select_category_filter(self, mode: str, category_id: int | None = None) -> None:
        """Select 'all', 'uncategorized', or ('category', id) and refresh models."""
        if self._is_closing or self._shutdown_completed:
            return
        self._category_filter = (mode, category_id)
        for row in range(self._category_list.count()):
            item = self._category_list.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == (
                mode,
                category_id,
            ):
                self._category_list.blockSignals(True)
                self._category_list.setCurrentRow(row)
                self._category_list.blockSignals(False)
                break
        self.refresh_models()

    # ------------------------------------------------------------ Async service ops

    def _submit_service_job(
        self,
        kind: str,
        fn: Callable[[], Any],
        context: object = None,
    ) -> int | None:
        if self._is_closing or self._shutdown_completed:
            return None

        with self._accounting_lock:
            job_id = self._alloc_id_locked()
            self._active_jobs[job_id] = kind

        task = _ServiceTask(
            job_id=job_id,
            kind=kind,
            context=context,
            fn=fn,
            bridge_ref=weakref.ref(self._bridge),
            accounting_lock=self._accounting_lock,
            active_jobs=self._active_jobs,
            pending_deliveries=self._pending_deliveries,
            next_delivery_id_fn=self._alloc_id_locked,
        )
        try:
            self._service_pool.start(task)
        except Exception:
            with self._accounting_lock:
                self._active_jobs.pop(job_id, None)
            self._report_error(f"无法提交后台任务: {kind}")
            return None
        return job_id

    def refresh_all(self) -> None:
        """Asynchronously refresh categories and model list."""
        if self._is_closing or self._shutdown_completed:
            return
        self.refresh_categories()
        self.refresh_models()

    def refresh_categories(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._categories_seq += 1
        seq = self._categories_seq
        self._submit_service_job("list_categories", self._service.list_categories, seq)

    def refresh_models(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        query, uncategorized_only = self.build_search_query()
        self._list_seq += 1
        seq = self._list_seq
        self._submit_service_job(
            "list_models",
            lambda q=query: self._service.list_models(q),
            (seq, uncategorized_only),
        )

    def select_model(self, model_id: int | None) -> None:
        """Select a model by ID (or None to clear) and trigger async path resolution."""
        if self._is_closing or self._shutdown_completed:
            return

        self._selection_seq += 1
        seq = self._selection_seq
        self._selected_model_id = model_id

        if model_id is None:
            self._preview.clear()
            return

        self.statusBar().showMessage(f"正在解析模型 #{model_id} 路径...")
        self._submit_service_job(
            "resolve_model_path",
            lambda mid=model_id: self._service.resolve_model_path(mid),
            (seq, model_id),
        )

    def import_model_async(self, source: Path, metadata: ModelMetadata) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self.statusBar().showMessage(f"正在导入 {source.name}...")
        self._submit_service_job(
            "import_model",
            lambda s=source, m=metadata: self._service.import_model(s, m),
            source.name,
        )

    def update_model_async(self, model_id: int, metadata: ModelMetadata) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self.statusBar().showMessage(f"正在更新模型 #{model_id}...")
        self._submit_service_job(
            "update_model",
            lambda mid=model_id, m=metadata: self._service.update_model(mid, m),
            model_id,
        )

    def delete_model_async(self, model_id: int) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self.statusBar().showMessage(f"正在删除模型 #{model_id}...")
        self._submit_service_job(
            "delete_model",
            lambda mid=model_id: self._service.delete_model(mid),
            model_id,
        )

    def export_model_async(self, model_id: int, destination: Path) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self.statusBar().showMessage(f"正在导出模型 #{model_id}...")
        self._submit_service_job(
            "export_model",
            lambda mid=model_id, d=destination: self._service.export_model(mid, d),
            (model_id, destination.name),
        )

    def create_category_async(self, name: str) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._submit_service_job(
            "create_category",
            lambda n=name: self._service.create_category(n),
            name,
        )

    def _request_thumbnail_path_async(self, model_id: int) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._submit_service_job(
            "resolve_thumbnail_path",
            lambda mid=model_id: self._service.resolve_thumbnail_path(mid),
            model_id,
        )

    # ----------------------------------------------------------- Service callback

    def _on_service_completed(
        self,
        delivery_id: int,
        job_id: int,
        kind: str,
        context: Any,
        result: Any,
        error: Exception | None,
    ) -> None:
        try:
            if self._is_closing or self._shutdown_completed:
                # Closing branch: settle delivery only; do not touch UI or start work.
                return

            if error is not None:
                self._handle_service_error(kind, context, error)
                return

            if kind == "list_categories":
                if context != self._categories_seq:
                    return
                self._populate_category_list(result)
            elif kind == "list_models":
                seq, uncategorized_only = context
                if seq != self._list_seq:
                    return
                records: list[ModelRecord] = result
                if uncategorized_only:
                    records = [r for r in records if r.category_id is None]
                self._populate_model_table(records)
            elif kind == "resolve_model_path":
                seq, model_id = context
                if seq != self._selection_seq or model_id != self._selected_model_id:
                    return
                self._preview.load_model(result)
            elif kind == "resolve_thumbnail_path":
                model_id = context
                self._update_row_thumbnail(model_id, result)
            elif kind == "import_model":
                record: ModelRecord = result
                self.statusBar().showMessage(f"导入成功: {record.name} (ID {record.id})")
                self.refresh_models()
                self._thumbnail_workflow.request(record.id)
            elif kind == "update_model":
                record = result
                self.statusBar().showMessage(f"已更新模型: {record.name} (ID {record.id})")
                self.refresh_models()
            elif kind == "delete_model":
                deleted_id: int = context
                self.statusBar().showMessage(f"已删除模型 #{deleted_id}")
                if self._selected_model_id == deleted_id:
                    self._selected_model_id = None
                    self._selection_seq += 1
                    self._preview.clear()
                self.refresh_models()
            elif kind == "export_model":
                model_id, dest_name = context
                self.statusBar().showMessage(f"模型 #{model_id} 已导出为 {dest_name}")
            elif kind == "create_category":
                cat: Category = result
                self.statusBar().showMessage(f"已创建分类: {cat.name}")
                self.refresh_categories()
        finally:
            with self._accounting_lock:
                self._pending_deliveries.discard(delivery_id)
            if self._is_closing and not self._shutdown_completed:
                QTimer.singleShot(0, self._poll_shutdown)

    def _handle_service_error(
        self, kind: str, context: Any, error: Exception
    ) -> None:
        if isinstance(error, DuplicateModelError):
            msg = f"模型已存在（已有 ID: {error.existing_id}），未重复导入。"
            self._report_error(msg)
            self._highlight_model_row(error.existing_id)
            return

        if isinstance(error, CadLibraryError):
            msg = str(error)
        else:
            msg = f"操作失败 ({kind})，请查看日志。"

        if kind == "resolve_model_path":
            seq, model_id = context
            if seq != self._selection_seq or model_id != self._selected_model_id:
                return
            self._preview.clear()

        self._report_error(msg)

    def _report_error(self, message: str) -> None:
        self._last_error = message
        self.statusBar().showMessage(f"错误: {message}")

    # ------------------------------------------------------------ Table & list UI

    def _populate_category_list(self, categories: list[Category]) -> None:
        self._categories = list(categories)
        self._category_list.blockSignals(True)
        self._category_list.clear()

        all_item = QListWidgetItem("全部模型")
        all_item.setData(Qt.ItemDataRole.UserRole, _ALL_CATEGORIES_KEY)
        self._category_list.addItem(all_item)

        uncat_item = QListWidgetItem("未分类")
        uncat_item.setData(Qt.ItemDataRole.UserRole, _UNCATEGORIZED_KEY)
        self._category_list.addItem(uncat_item)

        selected_row = 0
        for idx, cat in enumerate(self._categories, start=2):
            item = QListWidgetItem(cat.name)
            item.setData(Qt.ItemDataRole.UserRole, ("category", cat.id))
            self._category_list.addItem(item)
            if self._category_filter == ("category", cat.id):
                selected_row = idx

        if self._category_filter == _UNCATEGORIZED_KEY:
            selected_row = 1
        elif self._category_filter[0] == "category" and selected_row == 0:
            self._category_filter = _ALL_CATEGORIES_KEY

        self._category_list.setCurrentRow(selected_row)
        self._category_list.blockSignals(False)

    def _populate_model_table(self, records: list[ModelRecord]) -> None:
        self._models_by_id = {r.id: r for r in records}
        self._model_table.blockSignals(True)
        self._model_table.setRowCount(len(records))

        selected_row: int | None = None
        for row, record in enumerate(records):
            thumb_item = QTableWidgetItem()
            thumb_item.setIcon(self._placeholder_icon)
            thumb_item.setData(Qt.ItemDataRole.UserRole, record.id)

            name_item = QTableWidgetItem(record.name)
            fmt_item = QTableWidgetItem(record.format.upper())
            size_item = QTableWidgetItem(_format_size(record.size_bytes))
            tags_item = QTableWidgetItem(", ".join(record.tags))

            self._model_table.setItem(row, 0, thumb_item)
            self._model_table.setItem(row, 1, name_item)
            self._model_table.setItem(row, 2, fmt_item)
            self._model_table.setItem(row, 3, size_item)
            self._model_table.setItem(row, 4, tags_item)

            if record.id == self._selected_model_id:
                selected_row = row

        if selected_row is not None:
            self._model_table.selectRow(selected_row)
        else:
            self._model_table.clearSelection()
            if self._selected_model_id is not None:
                self._selected_model_id = None
                self._selection_seq += 1
                self._preview.clear()

        self._model_table.blockSignals(False)

        for record in records:
            if record.thumbnail_path is not None:
                self._request_thumbnail_path_async(record.id)

    def _find_row_by_model_id(self, model_id: int) -> int | None:
        for row in range(self._model_table.rowCount()):
            item = self._model_table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == model_id:
                return row
        return None

    def _highlight_model_row(self, model_id: int) -> None:
        row = self._find_row_by_model_id(model_id)
        if row is not None:
            self._model_table.selectRow(row)

    def _update_row_thumbnail(self, model_id: int, png_path: Path | None) -> None:
        row = self._find_row_by_model_id(model_id)
        if row is None:
            return
        item = self._model_table.item(row, 0)
        if item is None:
            return
        if png_path is not None and png_path.exists():
            pixmap = QPixmap(str(png_path))
            if not pixmap.isNull():
                item.setIcon(QIcon(pixmap))
                return
        item.setIcon(self._placeholder_icon)

    # -------------------------------------------------------------- UI event slots

    def _on_category_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._is_closing or current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            self._category_filter = data
            self.refresh_models()

    def _on_table_selection_changed(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        selected_rows = self._model_table.selectionModel().selectedRows()
        if not selected_rows:
            self.select_model(None)
            return
        row = selected_rows[0].row()
        item = self._model_table.item(row, 0)
        if item is None:
            self.select_model(None)
            return
        model_id = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(model_id, int):
            self.select_model(model_id)

    def _on_import_clicked(self) -> None:
        if self._is_closing:
            return
        file_path_str, _ = QFileDialog.getOpenFileName(
            self,
            "选择 CAD 模型文件",
            "",
            "CAD Models (*.step *.stp *.stl)",
        )
        if not file_path_str:
            return
        source = Path(file_path_str)
        dialog = ModelMetadataDialog(
            title="导入模型",
            categories=self._categories,
            initial=ModelMetadata(name=source.stem),
            parent=self,
        )
        if dialog.exec() == ModelMetadataDialog.DialogCode.Accepted:
            self.import_model_async(source, dialog.build_metadata())

    def _on_edit_clicked(self) -> None:
        if self._is_closing or self._selected_model_id is None:
            return
        record = self._models_by_id.get(self._selected_model_id)
        if record is None:
            return
        dialog = ModelMetadataDialog(
            title="编辑模型元数据",
            categories=self._categories,
            initial=ModelMetadata(
                name=record.name,
                description=record.description,
                category_id=record.category_id,
                tags=record.tags,
            ),
            parent=self,
        )
        if dialog.exec() == ModelMetadataDialog.DialogCode.Accepted:
            self.update_model_async(record.id, dialog.build_metadata())

    def _on_delete_clicked(self) -> None:
        if self._is_closing or self._selected_model_id is None:
            return
        record = self._models_by_id.get(self._selected_model_id)
        if record is None:
            return
        reply = QMessageBox.question(
            self,
            "删除模型",
            f"确定删除库内模型“{record.name}”吗？（不会删除原始源文件）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.delete_model_async(record.id)

    def _on_export_clicked(self) -> None:
        if self._is_closing or self._selected_model_id is None:
            return
        record = self._models_by_id.get(self._selected_model_id)
        if record is None:
            return
        suffix = ".step" if record.format == "step" else ".stl"
        dest_str, _ = QFileDialog.getSaveFileName(
            self,
            "导出模型副本",
            f"{record.name}{suffix}",
            f"CAD Model (*{suffix})",
        )
        if dest_str:
            self.export_model_async(record.id, Path(dest_str))

    def _on_new_category_clicked(self) -> None:
        if self._is_closing:
            return
        name, ok = QInputDialog.getText(self, "新建分类", "分类名称:")
        if ok and name.strip():
            self.create_category_async(name.strip())

    # ------------------------------------------------ Preview & Thumbnail signals

    def _on_preview_load_finished(self, source: Path) -> None:
        if self._is_closing:
            return
        self.statusBar().showMessage(f"预览已加载: {source.name}")

    def _on_preview_load_failed(self, _source: Path, message: str) -> None:
        if self._is_closing:
            return
        self._report_error(message)

    def _on_preview_status_changed(self, text: str) -> None:
        if self._is_closing or not text:
            return
        self.statusBar().showMessage(text)

    def _on_thumbnail_finished(self, model_id: int) -> None:
        if self._is_closing:
            return
        self.statusBar().showMessage(f"模型 #{model_id} 缩略图已更新")
        self._request_thumbnail_path_async(model_id)

    def _on_thumbnail_failed(self, model_id: int, message: str) -> None:
        if self._is_closing:
            return
        self._report_error(f"模型 #{model_id} 缩略图生成失败: {message}")

    def _on_thumbnail_cancelled(self, model_id: int) -> None:
        if self._is_closing:
            return
        self.statusBar().showMessage(f"模型 #{model_id} 缩略图任务已取消")

    # ------------------------------------------------------- Lifecycle & shutdown

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._initial_load_started and not self._is_closing:
            self._initial_load_started = True
            QTimer.singleShot(0, self.refresh_all)

    def begin_shutdown(self) -> None:
        """Start non-blocking coordinated shutdown of service jobs, preview, and workflow.

        Idempotent. Emits ``shutdown_finished`` once after all service workers,
        queued GUI deliveries, ``preview.shutdown_finished``,
        ``thumbnail_workflow.shutdown_finished``, and window cleanup complete.
        """
        if self._shutdown_completed or self._is_closing:
            return

        self._is_closing = True
        self._selection_seq += 1
        self._list_seq += 1
        self._categories_seq += 1
        self._toolbar.setEnabled(False)
        self._module_nav.setEnabled(False)
        self._category_list.setEnabled(False)
        self._model_table.setEnabled(False)
        self._new_category_btn.setEnabled(False)
        self.statusBar().showMessage("正在关闭，等待后台任务完成...")

        self._preview_shutdown_done = self._preview.state == "shutdown"
        self._workflow_shutdown_done = self._thumbnail_workflow.is_shutdown
        self._vc_shutdown_done = self._vc_workspace.is_shutdown

        if not self._preview_shutdown_done:
            self._preview.shutdown_finished.connect(
                self._on_preview_shutdown_finished, Qt.ConnectionType.QueuedConnection
            )
            self._preview.begin_shutdown()

        if not self._workflow_shutdown_done:
            self._thumbnail_workflow.shutdown_finished.connect(
                self._on_workflow_shutdown_finished, Qt.ConnectionType.QueuedConnection
            )
            self._thumbnail_workflow.begin_shutdown()

        if not self._vc_shutdown_done:
            self._vc_workspace.shutdown_finished.connect(
                self._on_vc_shutdown_finished, Qt.ConnectionType.QueuedConnection
            )
            self._vc_workspace.begin_shutdown()

        if not self._shutdown_timer.isActive():
            self._shutdown_timer.start()
        QTimer.singleShot(0, self._poll_shutdown)

    def _on_preview_shutdown_finished(self) -> None:
        self._preview_shutdown_done = True
        QTimer.singleShot(0, self._poll_shutdown)

    def _on_workflow_shutdown_finished(self) -> None:
        self._workflow_shutdown_done = True
        QTimer.singleShot(0, self._poll_shutdown)

    def _on_vc_shutdown_finished(self) -> None:
        self._vc_shutdown_done = True
        QTimer.singleShot(0, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        if not self._is_closing or self._shutdown_completed:
            return

        if (
            not self._preview_shutdown_done
            or not self._workflow_shutdown_done
            or not self._vc_shutdown_done
        ):
            return

        if not self._service_pool.waitForDone(0):
            return

        with self._accounting_lock:
            if self._active_jobs or self._pending_deliveries:
                return

        self._shutdown_timer.stop()
        self._cleanup_window_resources()
        self._shutdown_completed = True
        if not self._shutdown_emitted:
            self._shutdown_emitted = True
            self.shutdown_finished.emit()
        QTimer.singleShot(0, self.close)

    def _cleanup_window_resources(self) -> None:
        for sig, slot in (
            (self._bridge.completed, self._on_service_completed),
            (self._preview.load_finished, self._on_preview_load_finished),
            (self._preview.load_failed, self._on_preview_load_failed),
            (self._preview.status_changed, self._on_preview_status_changed),
            (self._preview.shutdown_finished, self._on_preview_shutdown_finished),
            (self._thumbnail_workflow.finished, self._on_thumbnail_finished),
            (self._thumbnail_workflow.failed, self._on_thumbnail_failed),
            (self._thumbnail_workflow.cancelled, self._on_thumbnail_cancelled),
            (
                self._thumbnail_workflow.shutdown_finished,
                self._on_workflow_shutdown_finished,
            ),
            (
                self._vc_workspace.shutdown_finished,
                self._on_vc_shutdown_finished,
            ),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

        self._models_by_id.clear()
        self._categories.clear()
        self._selected_model_id = None

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutdown_completed:
            event.accept()
            return
        event.ignore()
        self.begin_shutdown()
