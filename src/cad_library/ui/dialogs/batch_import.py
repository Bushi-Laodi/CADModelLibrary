"""Folder scanning and selection dialog for model batch imports."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import Category


@dataclass(frozen=True)
class BatchCandidate:
    source: Path
    relative_path: str
    format: str


@dataclass(frozen=True)
class BatchScanResult:
    root: Path
    candidates: tuple[BatchCandidate, ...]
    warnings: tuple[str, ...]


def _is_reparse_point(entry: os.DirEntry[str]) -> bool:
    try:
        attributes = entry.stat(follow_symlinks=False).st_file_attributes
    except AttributeError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def scan_model_folder(
    root: Path, *, include_step: bool, include_stl: bool,
) -> BatchScanResult:
    """Recursively collect matching regular files without following links."""
    root = root.resolve()
    suffixes: set[str] = set()
    if include_step:
        suffixes.update((".step", ".stp"))
    if include_stl:
        suffixes.add(".stl")

    candidates: list[BatchCandidate] = []
    warnings: list[str] = []

    def visit(directory: Path) -> None:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name.casefold())
        except OSError as exc:
            relative = directory.relative_to(root).as_posix() or "."
            warnings.append(f"无法读取目录 {relative}: {exc}")
            return
        for entry in entries:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            try:
                if entry.is_symlink() or _is_reparse_point(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    visit(path)
                elif entry.is_file(follow_symlinks=False):
                    suffix = path.suffix.lower()
                    if suffix in suffixes:
                        candidates.append(
                            BatchCandidate(
                                source=path,
                                relative_path=relative,
                                format="stl" if suffix == ".stl" else "step",
                            )
                        )
            except OSError as exc:
                warnings.append(f"无法读取条目 {relative}: {exc}")

    if not root.is_dir():
        return BatchScanResult(root, (), ("所选目录不存在或不可读取。",))
    visit(root)
    candidates.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
    return BatchScanResult(root, tuple(candidates), tuple(warnings))


class BatchImportDialog(QDialog):
    """Choose a directory, formats, and category while scanning in a worker."""

    scan_requested = pyqtSignal(object, bool, bool, int)

    def __init__(
        self,
        categories: list[Category],
        default_category_id: int | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("批量导入模型")
        self.resize(620, 500)
        self._scan_token = 0
        self._result: BatchScanResult | None = None

        layout = QVBoxLayout(self)
        form = QFormLayout()

        folder_row = QWidget(self)
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.folder_input = QLineEdit(folder_row)
        self.folder_input.setReadOnly(True)
        self.folder_input.setPlaceholderText("请选择包含 CAD 模型的文件夹")
        browse = QPushButton("浏览…", folder_row)
        browse.clicked.connect(self._browse)
        folder_layout.addWidget(self.folder_input, stretch=1)
        folder_layout.addWidget(browse)
        form.addRow("模型文件夹", folder_row)

        format_row = QWidget(self)
        format_layout = QHBoxLayout(format_row)
        format_layout.setContentsMargins(0, 0, 0, 0)
        self.step_check = QCheckBox("STEP (.step / .stp)", format_row)
        self.stl_check = QCheckBox("STL (.stl)", format_row)
        self.step_check.setChecked(True)
        self.stl_check.setChecked(True)
        self.step_check.toggled.connect(self._request_scan)
        self.stl_check.toggled.connect(self._request_scan)
        format_layout.addWidget(self.step_check)
        format_layout.addWidget(self.stl_check)
        format_layout.addStretch(1)
        form.addRow("文件类型", format_row)

        self.category_combo = QComboBox(self)
        self.category_combo.addItem("未分类", None)
        for category in categories:
            self.category_combo.addItem(category.name, category.id)
        default_index = self.category_combo.findData(default_category_id)
        self.category_combo.setCurrentIndex(max(0, default_index))
        form.addRow("目标分类", self.category_combo)
        layout.addLayout(form)

        self.summary_label = QLabel("选择目录后将递归扫描 STEP/STP 和 STL 文件。", self)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)
        self.file_list = QListWidget(self)
        self.file_list.setAlternatingRowColors(True)
        layout.addWidget(self.file_list, stretch=1)
        self.warning_label = QLabel("", self)
        self.warning_label.setWordWrap(True)
        self.warning_label.setStyleSheet("color: #9a5b16;")
        layout.addWidget(self.warning_label)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            Qt.Orientation.Horizontal,
            self,
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始导入")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    @property
    def candidates(self) -> tuple[BatchCandidate, ...]:
        return self._result.candidates if self._result is not None else ()

    @property
    def category_id(self) -> int | None:
        value = self.category_combo.currentData()
        return value if isinstance(value, int) else None

    def _browse(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "选择模型文件夹")
        if selected:
            self.folder_input.setText(selected)
            self._request_scan()

    def _request_scan(self) -> None:
        self._scan_token += 1
        self._result = None
        self.file_list.clear()
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        raw = self.folder_input.text().strip()
        if not raw:
            return
        if not self.step_check.isChecked() and not self.stl_check.isChecked():
            self.summary_label.setText("请至少选择一种文件类型。")
            return
        self.summary_label.setText("正在扫描所选文件夹…")
        self.warning_label.clear()
        self.scan_requested.emit(
            Path(raw), self.step_check.isChecked(), self.stl_check.isChecked(), self._scan_token
        )

    def apply_scan_result(self, token: int, result: BatchScanResult) -> None:
        if token != self._scan_token:
            return
        self._result = result
        step_count = sum(item.format == "step" for item in result.candidates)
        stl_count = sum(item.format == "stl" for item in result.candidates)
        self.summary_label.setText(
            f"匹配 {len(result.candidates)} 个模型文件（STEP {step_count}，STL {stl_count}）"
        )
        self.file_list.clear()
        self.file_list.addItems([item.relative_path for item in result.candidates])
        self.warning_label.setText("\n".join(result.warnings[:4]))
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(result.candidates)
        )
