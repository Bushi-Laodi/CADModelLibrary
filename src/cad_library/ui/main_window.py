"""Main desktop window coordinating ModelServicePort, Preview, and ThumbnailWorkflow."""

from __future__ import annotations

import logging
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PyQt6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QCloseEvent, QColor, QGuiApplication, QIcon, QPixmap, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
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
    QProgressDialog,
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
from cad_library.exceptions import CadLibraryError, DuplicateModelError, RepositoryError
from cad_library.ui.dialogs import (
    BatchCandidate,
    BatchImportDialog,
    ModelMetadataDialog,
    scan_model_folder,
)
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


class _BatchBridge(QObject):
    progress = pyqtSignal(int, int, int, str)


@dataclass(frozen=True)
class _BatchOutcome:
    successes: tuple[ModelRecord, ...]
    duplicates: tuple[tuple[str, int], ...]
    failures: tuple[tuple[str, str], ...]
    unprocessed: tuple[str, ...]
    cancelled: bool
    fatal_error: str | None


class _BatchImportTask(QRunnable):
    """Import one confirmed candidate list serially on a worker thread."""

    def __init__(
        self,
        *,
        job_id: int,
        service: ModelServicePort,
        candidates: tuple[BatchCandidate, ...],
        category_id: int | None,
        cancelled: threading.Event,
        bridge_ref: weakref.ReferenceType[_ServiceBridge],
        progress_ref: weakref.ReferenceType[_BatchBridge],
        accounting_lock: threading.Lock,
        active_jobs: dict[int, str],
        pending_deliveries: set[int],
        next_delivery_id_fn: Callable[[], int],
    ) -> None:
        super().__init__()
        self._job_id = job_id
        self._service = service
        self._candidates = candidates
        self._category_id = category_id
        self._cancelled = cancelled
        self._bridge_ref = bridge_ref
        self._progress_ref = progress_ref
        self._accounting_lock = accounting_lock
        self._active_jobs = active_jobs
        self._pending_deliveries = pending_deliveries
        self._next_delivery_id_fn = next_delivery_id_fn

    def run(self) -> None:
        successes: list[ModelRecord] = []
        duplicates: list[tuple[str, int]] = []
        failures: list[tuple[str, str]] = []
        fatal_error: str | None = None
        processed = 0
        try:
            if self._category_id is not None:
                try:
                    valid_ids = {category.id for category in self._service.list_categories()}
                    if self._category_id not in valid_ids:
                        fatal_error = "目标分类已不存在，批量导入未开始。"
                except RepositoryError as exc:
                    fatal_error = str(exc)
                except Exception:
                    logger.exception("Unexpected error checking the batch target category")
                    fatal_error = "无法确认目标分类，批量导入未开始。"

            if fatal_error is None:
                for candidate in self._candidates:
                    if self._cancelled.is_set():
                        break
                    if self._category_id is not None:
                        try:
                            valid_ids = {category.id for category in self._service.list_categories()}
                            if self._category_id not in valid_ids:
                                fatal_error = "目标分类已不存在，已停止后续导入。"
                                break
                        except RepositoryError as exc:
                            fatal_error = str(exc)
                            break
                        except Exception:
                            logger.exception("Unexpected error checking the batch target category")
                            fatal_error = "无法确认目标分类，已停止后续导入。"
                            break
                    try:
                        record = self._service.import_model(
                            candidate.source,
                            ModelMetadata(
                                name=candidate.source.stem,
                                category_id=self._category_id,
                            ),
                        )
                        successes.append(record)
                    except DuplicateModelError as exc:
                        duplicates.append((candidate.relative_path, exc.existing_id))
                    except RepositoryError as exc:
                        fatal_error = str(exc)
                        break
                    except CadLibraryError as exc:
                        failures.append((candidate.relative_path, str(exc)))
                    except Exception:
                        logger.exception(
                            "Unexpected error importing batch candidate %s",
                            candidate.relative_path,
                        )
                        failures.append((candidate.relative_path, "发生未预期的导入错误。"))
                    processed += 1
                    progress = self._progress_ref()
                    if progress is not None:
                        try:
                            progress.progress.emit(
                                self._job_id,
                                processed,
                                len(self._candidates),
                                candidate.relative_path,
                            )
                        except RuntimeError:
                            pass

            unprocessed = tuple(
                candidate.relative_path for candidate in self._candidates[processed:]
            )
            outcome = _BatchOutcome(
                tuple(successes),
                tuple(duplicates),
                tuple(failures),
                unprocessed,
                self._cancelled.is_set(),
                fatal_error,
            )
            bridge = self._bridge_ref()
            if bridge is not None:
                with self._accounting_lock:
                    delivery_id = self._next_delivery_id_fn()
                    self._pending_deliveries.add(delivery_id)
                try:
                    bridge.completed.emit(
                        delivery_id,
                        self._job_id,
                        "batch_import",
                        None,
                        outcome,
                        None,
                    )
                except RuntimeError:
                    with self._accounting_lock:
                        self._pending_deliveries.discard(delivery_id)
        finally:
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
        self._counts_seq: int = 0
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
        self._batch_cancel: threading.Event | None = None
        self._batch_job_id: int | None = None
        self._batch_dialog: BatchImportDialog | None = None
        self._batch_progress: QProgressDialog | None = None
        self._category_counts: dict[int | None, int] = {}
        self._total_model_count = 0

        self._service_pool = QThreadPool(self)
        self._service_pool.setMaxThreadCount(4)

        self._bridge = _ServiceBridge(self)
        self._bridge.completed.connect(
            self._on_service_completed, Qt.ConnectionType.QueuedConnection
        )
        self._batch_bridge = _BatchBridge(self)
        self._batch_bridge.progress.connect(
            self._on_batch_progress, Qt.ConnectionType.QueuedConnection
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
        self._toolbar.hide()
        if is_library:
            self._module_stack.setCurrentWidget(self._library_page)
        else:
            self._module_stack.setCurrentWidget(self._vc_workspace)
            self._vc_workspace.ensure_loaded()

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self) -> None:
        # Keep QAction objects for keyboard/menu integration and compatibility,
        # but place the visible controls inside the model-library page.
        self._toolbar = QToolBar("主工具栏", self)
        self._toolbar.setMovable(False)
        self.addToolBar(self._toolbar)
        self._toolbar.hide()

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

        self._library_page = QWidget(self)
        self._library_page.setObjectName("libraryPage")
        page_layout = QVBoxLayout(self._library_page)
        page_layout.setContentsMargins(20, 18, 20, 14)
        page_layout.setSpacing(14)

        page_header = QHBoxLayout()
        title_col = QVBoxLayout()
        title = QLabel("模型库", self._library_page)
        title.setObjectName("pageTitle")
        self._library_count_label = QLabel("0 个模型", self._library_page)
        self._library_count_label.setObjectName("mutedText")
        title_col.addWidget(title)
        title_col.addWidget(self._library_count_label)
        page_header.addLayout(title_col)
        page_header.addStretch(1)
        self._refresh_btn = QPushButton("刷新", self._library_page)
        self._batch_import_btn = QPushButton("批量导入", self._library_page)
        self._import_btn = QPushButton("＋  导入模型", self._library_page)
        self._import_btn.setObjectName("primaryButton")
        self._refresh_btn.clicked.connect(self.refresh_all)
        self._batch_import_btn.clicked.connect(self._on_batch_import_clicked)
        self._import_btn.clicked.connect(self._on_import_clicked)
        page_header.addWidget(self._refresh_btn)
        page_header.addWidget(self._batch_import_btn)
        page_header.addWidget(self._import_btn)
        page_layout.addLayout(page_header)

        # Left pane: category navigation and management.
        left_panel = QFrame(self._library_page)
        left_panel.setObjectName("libraryPanel")
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(10, 10, 10, 10)
        category_head = QHBoxLayout()
        category_head.addWidget(QLabel("分类", left_panel))
        category_head.addStretch(1)
        self._new_category_btn = QPushButton("＋", left_panel)
        self._new_category_btn.setToolTip("新建分类")
        self._new_category_btn.setFixedWidth(32)
        self._new_category_btn.clicked.connect(self._on_new_category_clicked)
        category_head.addWidget(self._new_category_btn)
        left_layout.addLayout(category_head)

        self._category_list = QListWidget(left_panel)
        self._category_list.currentItemChanged.connect(self._on_category_changed)
        left_layout.addWidget(self._category_list, stretch=1)
        category_actions = QHBoxLayout()
        self._rename_category_btn = QPushButton("重命名", left_panel)
        self._delete_category_btn = QPushButton("删除", left_panel)
        self._delete_category_btn.setObjectName("dangerButton")
        self._rename_category_btn.clicked.connect(self._on_rename_category_clicked)
        self._delete_category_btn.clicked.connect(self._on_delete_category_clicked)
        category_actions.addWidget(self._rename_category_btn)
        category_actions.addWidget(self._delete_category_btn)
        left_layout.addLayout(category_actions)

        # Middle pane: search, filters, model table, and model operations.
        middle_panel = QFrame(self._library_page)
        middle_panel.setObjectName("libraryPanel")
        middle_layout = QVBoxLayout(middle_panel)
        middle_layout.setContentsMargins(10, 10, 10, 10)
        list_head = QHBoxLayout()
        list_head.addWidget(QLabel("模型列表", middle_panel))
        list_head.addStretch(1)
        self._shown_count_label = QLabel("显示 0 个", middle_panel)
        self._shown_count_label.setObjectName("mutedText")
        list_head.addWidget(self._shown_count_label)
        middle_layout.addLayout(list_head)

        filters = QHBoxLayout()
        self._search_input = QLineEdit(middle_panel)
        self._search_input.setPlaceholderText("搜索名称或描述…")
        self._search_input.returnPressed.connect(self.refresh_models)
        filters.addWidget(self._search_input, stretch=1)
        self._format_combo = QComboBox(middle_panel)
        self._format_combo.addItem("全部格式", None)
        self._format_combo.addItem("STEP", "step")
        self._format_combo.addItem("STL", "stl")
        self._format_combo.currentIndexChanged.connect(self.refresh_models)
        filters.addWidget(self._format_combo)
        self._tag_input = QLineEdit(middle_panel)
        self._tag_input.setPlaceholderText("标签（逗号分隔）")
        self._tag_input.returnPressed.connect(self.refresh_models)
        filters.addWidget(self._tag_input)
        self._search_btn = QPushButton("搜索", middle_panel)
        self._search_btn.clicked.connect(self.refresh_models)
        filters.addWidget(self._search_btn)
        middle_layout.addLayout(filters)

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
        self._empty_label = QLabel("模型库为空，点击“导入模型”开始使用。", middle_panel)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setObjectName("mutedText")
        self._empty_label.hide()
        middle_layout.addWidget(self._empty_label, stretch=1)
        model_actions = QHBoxLayout()
        model_actions.addStretch(1)
        self._edit_btn = QPushButton("编辑", middle_panel)
        self._delete_btn = QPushButton("删除", middle_panel)
        self._delete_btn.setObjectName("dangerButton")
        self._export_btn = QPushButton("导出", middle_panel)
        self._edit_btn.clicked.connect(self._on_edit_clicked)
        self._delete_btn.clicked.connect(self._on_delete_clicked)
        self._export_btn.clicked.connect(self._on_export_clicked)
        model_actions.addWidget(self._edit_btn)
        model_actions.addWidget(self._delete_btn)
        model_actions.addWidget(self._export_btn)
        middle_layout.addLayout(model_actions)

        # Right pane: existing VTK preview plus model facts.
        right_panel = QFrame(self._library_page)
        right_panel.setObjectName("libraryPanel")
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(10, 10, 10, 10)
        preview_head = QHBoxLayout()
        preview_head.addWidget(QLabel("三维模型预览", right_panel))
        preview_head.addStretch(1)
        self._reset_view_btn = QPushButton("重置视角", right_panel)
        self._reset_view_btn.clicked.connect(self._preview.reset_camera)
        preview_head.addWidget(self._reset_view_btn)
        right_layout.addLayout(preview_head)
        self._preview.setParent(right_panel)
        right_layout.addWidget(self._preview, stretch=1)
        self._detail_name = QLabel("请选择一个模型", right_panel)
        self._detail_name.setObjectName("detailTitle")
        self._detail_description = QLabel("", right_panel)
        self._detail_description.setWordWrap(True)
        self._detail_description.setObjectName("mutedText")
        self._detail_facts = QLabel("", right_panel)
        self._detail_facts.setWordWrap(True)
        right_layout.addWidget(self._detail_name)
        right_layout.addWidget(self._detail_description)
        right_layout.addWidget(self._detail_facts)

        splitter = QSplitter(Qt.Orientation.Horizontal, self._library_page)
        splitter.addWidget(left_panel)
        splitter.addWidget(middle_panel)
        splitter.addWidget(right_panel)
        splitter.setSizes([180, 500, 520])
        page_layout.addWidget(splitter, stretch=1)

        self._library_page.setStyleSheet(
            "#libraryPage { background-color: #f2f5f9; color: #182535; }"
            "#libraryPanel { background-color: white; border: 1px solid #dce5ef;"
            " border-radius: 10px; }"
            "#pageTitle { font-size: 25px; font-weight: 700; }"
            "#detailTitle { font-size: 16px; font-weight: 700; }"
            "#mutedText { color: #566b84; }"
            "QPushButton { min-height: 28px; padding: 3px 10px; border: 1px solid #d4dfed;"
            " border-radius: 6px; background-color: #f8faff; font-weight: 600; }"
            "QPushButton:hover { background-color: #edf4ff; border-color: #adcaee; }"
            "QPushButton:disabled { color: #97a5b5; background-color: #f4f6f8; }"
            "#primaryButton { color: white; background-color: #2356bf; border-color: #2356bf; }"
            "#dangerButton { color: #972d37; }"
            "QLineEdit, QComboBox { min-height: 30px; border: 1px solid #d7e1ef;"
            " border-radius: 6px; background-color: #fbfcff; padding: 2px 7px; }"
            "QListWidget { border: 0; background: transparent; outline: none; }"
            "QListWidget::item { min-height: 31px; border-radius: 6px; padding: 3px 6px; }"
            "QListWidget::item:selected { color: #204ca5; background-color: #eaf1ff; }"
            "QTableWidget { border: 0; gridline-color: #edf1f6; background: white; }"
            "QHeaderView::section { background-color: #f4f7fc; color: #4e6480;"
            " border: 0; border-bottom: 1px solid #e8eef7; padding: 5px; }"
        )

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
        self._update_model_action_state()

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
        self.refresh_category_counts()
        self.refresh_models()

    def refresh_categories(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._categories_seq += 1
        seq = self._categories_seq
        self._submit_service_job("list_categories", self._service.list_categories, seq)

    def refresh_category_counts(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._counts_seq += 1
        seq = self._counts_seq
        self._submit_service_job(
            "list_category_counts",
            lambda: self._service.list_models(SearchQuery()),
            seq,
        )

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

    def rename_category_async(self, category_id: int, name: str) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        self._submit_service_job(
            "rename_category",
            lambda cid=category_id, n=name: self._service.rename_category(cid, n),
            category_id,
        )

    def delete_category_async(self, category_id: int) -> None:
        if self._is_closing or self._shutdown_completed or self._batch_job_id is not None:
            return
        self._submit_service_job(
            "delete_category",
            lambda cid=category_id: self._service.delete_category(cid),
            category_id,
        )

    def start_batch_import(
        self, candidates: tuple[BatchCandidate, ...], category_id: int | None,
    ) -> int | None:
        """Start one serial batch; exposed for focused UI tests."""
        if (
            self._is_closing
            or self._shutdown_completed
            or self._batch_job_id is not None
            or not candidates
        ):
            return None
        with self._accounting_lock:
            job_id = self._alloc_id_locked()
            self._active_jobs[job_id] = "batch_import"
        cancelled = threading.Event()
        self._batch_cancel = cancelled
        self._batch_job_id = job_id
        task = _BatchImportTask(
            job_id=job_id,
            service=self._service,
            candidates=candidates,
            category_id=category_id,
            cancelled=cancelled,
            bridge_ref=weakref.ref(self._bridge),
            progress_ref=weakref.ref(self._batch_bridge),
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
            self._batch_cancel = None
            self._batch_job_id = None
            self._report_error("无法启动批量导入任务。")
            return None

        progress = QProgressDialog("准备批量导入…", "取消", 0, len(candidates), self)
        progress.setWindowTitle("批量导入模型")
        # A modal QProgressDialog pumps events in setValue(), which can deliver
        # batch completion and dispose of this dialog inside a progress callback.
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.canceled.connect(cancelled.set)
        self._batch_progress = progress
        self._set_batch_active(True)
        progress.show()
        return job_id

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
            elif kind == "list_category_counts":
                if context != self._counts_seq:
                    return
                records: list[ModelRecord] = result
                counts: dict[int | None, int] = {}
                for record in records:
                    counts[record.category_id] = counts.get(record.category_id, 0) + 1
                self._category_counts = counts
                self._total_model_count = len(records)
                self._library_count_label.setText(f"{len(records)} 个模型")
                self._update_category_labels()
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
                self.refresh_all()
                self._thumbnail_workflow.request(record.id)
            elif kind == "update_model":
                record = result
                self.statusBar().showMessage(f"已更新模型: {record.name} (ID {record.id})")
                self.refresh_all()
            elif kind == "delete_model":
                deleted_id: int = context
                self.statusBar().showMessage(f"已删除模型 #{deleted_id}")
                if self._selected_model_id == deleted_id:
                    self._selected_model_id = None
                    self._selection_seq += 1
                    self._preview.clear()
                self.refresh_all()
            elif kind == "export_model":
                model_id, dest_name = context
                self.statusBar().showMessage(f"模型 #{model_id} 已导出为 {dest_name}")
            elif kind == "create_category":
                cat: Category = result
                self.statusBar().showMessage(f"已创建分类: {cat.name}")
                self.refresh_categories()
            elif kind == "rename_category":
                cat = result
                self.statusBar().showMessage(f"已将分类重命名为“{cat.name}”")
                self.refresh_categories()
                self.refresh_models()
            elif kind == "delete_category":
                self._category_filter = _UNCATEGORIZED_KEY
                self.statusBar().showMessage("分类已删除，原有模型已移至“未分类”")
                self.refresh_all()
            elif kind == "scan_batch":
                dialog, token = context
                if dialog is self._batch_dialog and dialog.isVisible():
                    dialog.apply_scan_result(token, result)
            elif kind == "batch_import":
                self._finish_batch_import(result)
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

        if kind in ("create_category", "rename_category"):
            self._report_error("分类名称不可用；请检查名称是否为空、重复或使用了保留名称。")
            return
        if kind == "delete_category":
            self._report_error("无法删除该分类，请刷新后重试。")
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

    def _on_batch_progress(
        self, job_id: int, completed: int, total: int, relative_path: str,
    ) -> None:
        if self._is_closing or job_id != self._batch_job_id:
            return
        if self._batch_progress is not None:
            self._batch_progress.setMaximum(total)
            self._batch_progress.setValue(completed)
            self._batch_progress.setLabelText(
                f"正在导入 {completed}/{total}\n{relative_path}"
            )

    def _finish_batch_import(self, outcome: _BatchOutcome) -> None:
        if self._batch_progress is not None:
            self._batch_progress.close()
            self._batch_progress.deleteLater()
            self._batch_progress = None
        self._batch_job_id = None
        self._batch_cancel = None
        self._set_batch_active(False)
        for record in outcome.successes:
            self._thumbnail_workflow.request(record.id)
        self.refresh_all()

        summary = (
            f"成功 {len(outcome.successes)}，重复 {len(outcome.duplicates)}，"
            f"失败 {len(outcome.failures)}，未处理 {len(outcome.unprocessed)}。"
        )
        details = [summary]
        if outcome.cancelled:
            details.append("任务已按请求取消。")
        if outcome.fatal_error:
            details.append(f"停止原因：{outcome.fatal_error}")
        for path, reason in outcome.failures[:12]:
            details.append(f"{path}：{reason}")
        if len(outcome.failures) > 12:
            details.append(f"另有 {len(outcome.failures) - 12} 个失败项。")
        self.statusBar().showMessage(summary)
        QMessageBox.information(self, "批量导入完成", "\n".join(details))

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
        all_item.setData(Qt.ItemDataRole.UserRole + 1, "全部模型")
        self._category_list.addItem(all_item)

        uncat_item = QListWidgetItem("未分类")
        uncat_item.setData(Qt.ItemDataRole.UserRole, _UNCATEGORIZED_KEY)
        uncat_item.setData(Qt.ItemDataRole.UserRole + 1, "未分类")
        self._category_list.addItem(uncat_item)

        selected_row = 0
        for idx, cat in enumerate(self._categories, start=2):
            item = QListWidgetItem(cat.name)
            item.setData(Qt.ItemDataRole.UserRole, ("category", cat.id))
            item.setData(Qt.ItemDataRole.UserRole + 1, cat.name)
            self._category_list.addItem(item)
            if self._category_filter == ("category", cat.id):
                selected_row = idx

        if self._category_filter == _UNCATEGORIZED_KEY:
            selected_row = 1
        elif self._category_filter[0] == "category" and selected_row == 0:
            self._category_filter = _ALL_CATEGORIES_KEY

        self._category_list.setCurrentRow(selected_row)
        self._category_list.blockSignals(False)
        self._update_category_labels()
        self._update_category_action_state()

    def _update_category_labels(self) -> None:
        for row in range(self._category_list.count()):
            item = self._category_list.item(row)
            if item is None:
                continue
            key = item.data(Qt.ItemDataRole.UserRole)
            name = item.data(Qt.ItemDataRole.UserRole + 1)
            if key == _ALL_CATEGORIES_KEY:
                count = self._total_model_count
            elif key == _UNCATEGORIZED_KEY:
                count = self._category_counts.get(None, 0)
            elif isinstance(key, tuple) and key[0] == "category":
                count = self._category_counts.get(key[1], 0)
            else:
                count = 0
            item.setText(f"{name}    {count}")

    def _selected_category(self) -> Category | None:
        current = self._category_list.currentItem()
        if current is None:
            return None
        key = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, tuple) or key[0] != "category":
            return None
        return next((category for category in self._categories if category.id == key[1]), None)

    def _update_category_action_state(self) -> None:
        manageable = self._selected_category() is not None
        self._rename_category_btn.setEnabled(manageable and not self._is_closing)
        self._delete_category_btn.setEnabled(
            manageable and not self._is_closing and self._batch_job_id is None
        )

    def _set_batch_active(self, active: bool) -> None:
        self._batch_import_btn.setEnabled(not active and not self._is_closing)
        self._import_btn.setEnabled(not active and not self._is_closing)
        self._new_category_btn.setEnabled(not active and not self._is_closing)
        self._rename_category_btn.setEnabled(
            not active and not self._is_closing and self._selected_category() is not None
        )
        self._delete_category_btn.setEnabled(
            not active and not self._is_closing and self._selected_category() is not None
        )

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
        self._shown_count_label.setText(f"显示 {len(records)} 个")
        self._empty_label.setText(
            "模型库为空，点击“导入模型”开始使用。"
            if self._total_model_count == 0
            else "没有符合当前筛选条件的模型。"
        )
        self._empty_label.setVisible(not records)
        self._model_table.setVisible(bool(records))
        self._update_model_action_state()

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
            self._update_category_action_state()
            self.refresh_models()

    def _on_table_selection_changed(self) -> None:
        if self._is_closing or self._shutdown_completed:
            return
        selected_rows = self._model_table.selectionModel().selectedRows()
        if not selected_rows:
            self.select_model(None)
            self._update_model_action_state()
            return
        row = selected_rows[0].row()
        item = self._model_table.item(row, 0)
        if item is None:
            self.select_model(None)
            return
        model_id = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(model_id, int):
            self.select_model(model_id)
        self._update_model_action_state()

    def _update_model_action_state(self) -> None:
        record = self._models_by_id.get(self._selected_model_id or -1)
        enabled = record is not None and not self._is_closing
        for control in (self._edit_btn, self._delete_btn, self._export_btn, self._reset_view_btn):
            control.setEnabled(enabled)
        self._action_edit.setEnabled(enabled)
        self._action_delete.setEnabled(enabled)
        self._action_export.setEnabled(enabled)
        self._action_reset_cam.setEnabled(enabled)
        if record is None:
            self._detail_name.setText("请选择一个模型")
            self._detail_description.clear()
            self._detail_facts.clear()
            return
        category_name = next(
            (category.name for category in self._categories if category.id == record.category_id),
            "未分类",
        )
        self._detail_name.setText(record.name)
        self._detail_description.setText(record.description)
        self._detail_facts.setText(
            f"格式  {record.format.upper()}    大小  {_format_size(record.size_bytes)}    "
            f"分类  {category_name}"
        )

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

    def _on_rename_category_clicked(self) -> None:
        if self._is_closing:
            return
        category = self._selected_category()
        if category is None:
            return
        name, ok = QInputDialog.getText(
            self,
            "重命名分类",
            "分类名称:",
            QLineEdit.EchoMode.Normal,
            category.name,
        )
        if ok and name.strip() and name.strip() != category.name:
            self.rename_category_async(category.id, name)

    def _on_delete_category_clicked(self) -> None:
        if self._is_closing or self._batch_job_id is not None:
            return
        category = self._selected_category()
        if category is None:
            return
        affected = self._category_counts.get(category.id, 0)
        message = f"确定删除分类“{category.name}”吗？"
        if affected:
            message += f"\n该分类下的 {affected} 个模型将移至“未分类”。"
        reply = QMessageBox.question(
            self,
            "删除分类",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.delete_category_async(category.id)

    def _on_batch_import_clicked(self) -> None:
        if self._is_closing or self._batch_job_id is not None:
            return
        category = self._selected_category()
        dialog = BatchImportDialog(
            self._categories,
            category.id if category is not None else None,
            self,
        )
        self._batch_dialog = dialog

        def request_scan(
            root: Path, include_step: bool, include_stl: bool, token: int,
        ) -> None:
            self._submit_service_job(
                "scan_batch",
                lambda r=root, step=include_step, stl=include_stl: scan_model_folder(
                    r, include_step=step, include_stl=stl
                ),
                (dialog, token),
            )

        dialog.scan_requested.connect(request_scan)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        candidates = dialog.candidates
        category_id = dialog.category_id
        self._batch_dialog = None
        dialog.deleteLater()
        if accepted and candidates:
            self.start_batch_import(candidates, category_id)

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
        self._counts_seq += 1
        if self._batch_cancel is not None:
            self._batch_cancel.set()
        self._toolbar.setEnabled(False)
        self._module_nav.setEnabled(False)
        self._category_list.setEnabled(False)
        self._model_table.setEnabled(False)
        self._new_category_btn.setEnabled(False)
        self._rename_category_btn.setEnabled(False)
        self._delete_category_btn.setEnabled(False)
        self._batch_import_btn.setEnabled(False)
        self._import_btn.setEnabled(False)
        self._refresh_btn.setEnabled(False)
        if self._batch_progress is not None:
            self._batch_progress.setLabelText("正在关闭，等待当前文件导入完成…")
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
        self._batch_cancel = None
        self._batch_job_id = None
        if self._batch_progress is not None:
            self._batch_progress.close()
            self._batch_progress.deleteLater()
            self._batch_progress = None

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutdown_completed:
            event.accept()
            return
        event.ignore()
        self.begin_shutdown()
