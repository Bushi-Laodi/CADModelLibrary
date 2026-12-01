"""Modal dialogs for importing and editing CAD model metadata."""

from __future__ import annotations

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from cad_library.contracts import Category, ModelMetadata


class ModelMetadataDialog(QDialog):
    """Dialog for collecting or editing ModelMetadata fields."""

    def __init__(
        self,
        *,
        title: str,
        categories: list[Category],
        initial: ModelMetadata | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(380)

        self._name_edit = QLineEdit(self)
        self._desc_edit = QPlainTextEdit(self)
        self._desc_edit.setFixedHeight(80)

        self._category_combo = QComboBox(self)
        self._category_combo.addItem("未分类", None)
        for cat in categories:
            self._category_combo.addItem(cat.name, cat.id)

        self._tags_edit = QLineEdit(self)
        self._tags_edit.setPlaceholderText("以逗号分隔，例如: gear, prototype")

        self._error_label = QLabel(self)
        self._error_label.setStyleSheet("color: #c62828;")
        self._error_label.hide()

        if initial is not None:
            self._name_edit.setText(initial.name)
            self._desc_edit.setPlainText(initial.description)
            if initial.category_id is not None:
                idx = self._category_combo.findData(initial.category_id)
                if idx >= 0:
                    self._category_combo.setCurrentIndex(idx)
            self._tags_edit.setText(", ".join(initial.tags))

        form = QFormLayout()
        form.addRow("名称 *:", self._name_edit)
        form.addRow("分类:", self._category_combo)
        form.addRow("标签:", self._tags_edit)
        form.addRow("描述:", self._desc_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._error_label)
        layout.addWidget(buttons)

    def _on_accept(self) -> None:
        if not self._name_edit.text().strip():
            self._error_label.setText("模型名称不能为空。")
            self._error_label.show()
            return
        self.accept()

    def build_metadata(self) -> ModelMetadata:
        """Build a normalized ModelMetadata instance from dialog inputs."""
        name = self._name_edit.text().strip()
        description = self._desc_edit.toPlainText().strip()
        category_id = self._category_combo.currentData()
        raw_tags = [t.strip() for t in self._tags_edit.text().split(",")]
        tags = tuple(dict.fromkeys(t for t in raw_tags if t))
        return ModelMetadata(
            name=name,
            description=description,
            category_id=category_id,
            tags=tags,
        )
