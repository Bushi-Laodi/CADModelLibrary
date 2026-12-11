"""ModelServicePort implementation with work-unit scoped database access."""

from datetime import datetime, timezone
import logging
from pathlib import Path
from threading import Lock

from cad_library.config import LibraryConfig
from cad_library.contracts import (
    CadLoaderPort, Category, ModelFormat, ModelMetadata, ModelRecord, SearchQuery,
)
from cad_library.core.storage.files import FileStorage
from cad_library.exceptions import (
    DuplicateModelError, ModelNotFoundError, RepositoryError, StorageError, ValidationError,
)
from cad_library.repositories.database import Database
from cad_library.repositories.records import Session, normalized_name

_LOG = logging.getLogger(__name__)
_FORMATS: dict[str, ModelFormat] = {".stp": "step", ".step": "step", ".stl": "stl"}
_RESERVED_CATEGORY_NAMES = frozenset(("全部模型", "未分类"))


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _metadata(metadata: ModelMetadata) -> ModelMetadata:
    if not isinstance(metadata.description, str):
        raise ValidationError("The description must be text.")
    if not isinstance(metadata.tags, tuple):
        raise ValidationError("Tags must be a tuple of names.")
    return ModelMetadata(
        normalized_name(metadata.name), metadata.description, metadata.category_id,
        tuple(dict.fromkeys(normalized_name(tag) for tag in metadata.tags)),
    )


class ModelService:
    """One shareable instance per library in the application process."""

    def __init__(self, config: LibraryConfig, database: Database, cad_loader: CadLoaderPort) -> None:
        if database.path.parent.parent != config.data_root:
            raise ValueError("Database and file storage must use the same data root.")
        self._database = database
        self._storage = FileStorage(config)
        self._cad_loader = cad_loader
        self._files_lock = Lock()

    @staticmethod
    def _record(session: Session, model_id: int) -> ModelRecord:
        record = session.models.get_by_id(model_id)
        if record is None:
            raise ModelNotFoundError("The model does not exist.")
        return record

    @staticmethod
    def _tag_ids(session: Session, metadata: ModelMetadata) -> tuple[int, ...]:
        if metadata.category_id is not None and session.categories.get_by_id(metadata.category_id) is None:
            raise ValidationError("The selected category does not exist.")
        return tuple(session.tags.get_or_create_ids(metadata.tags).values())

    def _clean(self, relative: str | None) -> None:
        if relative is not None:
            try:
                self._storage.remove(relative)
            except StorageError:
                _LOG.warning("A managed file could not be cleaned up.")

    def _clean_failed_publish(self, model_id: int, relative: str) -> None:
        try:
            with self._database.connect() as session:
                record = session.models.get_by_id(model_id)
                referenced = record is not None and relative in (
                    record.file_path, record.thumbnail_path,
                )
        except RepositoryError:
            _LOG.warning("The published file was retained because its database state is unknown.")
            return
        # Each publish uses a new unique path under the file-operation lock.
        if not referenced:
            self._clean(relative)

    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord:
        metadata = _metadata(metadata)
        model_format = _FORMATS.get(source.suffix.lower())
        if model_format is None:
            raise ValidationError("Only STEP and STL files are supported.")
        with self._files_lock, self._storage.stage_copy(source, f".{model_format}") as staged:
            sha256, size_bytes = self._storage.digest(staged)
            with self._database.connect() as session:
                existing = session.models.find_by_sha256(sha256)
            if existing is not None:
                raise DuplicateModelError(existing.id)
            self._cad_loader.validate(staged)
            relative = self._storage.new_path("models", f".{model_format}")
            published = False
            try:
                with self._database.transaction() as session:
                    record = session.models.insert(
                        name=metadata.name, description=metadata.description,
                        category_id=metadata.category_id, tag_ids=self._tag_ids(session, metadata),
                        format=model_format, file_path=relative, sha256=sha256,
                        size_bytes=size_bytes, created_at=_timestamp(),
                    )
                    self._storage.publish(staged, relative)
                    published = True
            except BaseException:
                if published:
                    self._clean_failed_publish(record.id, relative)
                raise
            return record

    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]:
        with self._database.connect() as session:
            return session.models.search(query)

    def get_model(self, model_id: int) -> ModelRecord:
        with self._database.connect() as session:
            return self._record(session, model_id)

    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord:
        metadata = _metadata(metadata)
        with self._database.transaction() as session:
            previous = self._record(session, model_id)
            updated = session.models.update_metadata(
                model_id, name=metadata.name, description=metadata.description,
                category_id=metadata.category_id, tag_ids=self._tag_ids(session, metadata),
                updated_at=max(_timestamp(), previous.updated_at),
            )
        return updated

    def delete_model(self, model_id: int) -> None:
        with self._files_lock:
            with self._database.transaction() as session:
                record = self._record(session, model_id)
                session.models.delete(model_id)
            self._clean(record.file_path)
            self._clean(record.thumbnail_path)

    def resolve_model_path(self, model_id: int) -> Path:
        return self._storage.existing(self.get_model(model_id).file_path)

    def resolve_thumbnail_path(self, model_id: int) -> Path | None:
        relative = self.get_model(model_id).thumbnail_path
        return self._storage.existing(relative) if relative is not None else None

    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord:
        with self._files_lock, self._storage.stage_copy(png_path, ".png") as staged:
            self._storage.validate_png(staged)
            relative = self._storage.new_path("thumbnails", ".png")
            published = False
            try:
                with self._database.transaction() as session:
                    previous = self._record(session, model_id)
                    record = session.models.update_thumbnail_path(model_id, relative)
                    self._storage.publish(staged, relative)
                    published = True
            except BaseException:
                if published:
                    self._clean_failed_publish(model_id, relative)
                raise
            self._clean(previous.thumbnail_path)
            return record

    def export_model(self, model_id: int, destination: Path) -> Path:
        with self._files_lock:
            record = self.get_model(model_id)
            return self._storage.export(record.file_path, destination)

    def list_categories(self) -> list[Category]:
        with self._database.connect() as session:
            return session.categories.list_all()

    def create_category(self, name: str) -> Category:
        name = self._category_name(name)
        with self._database.transaction() as session:
            category = session.categories.create(name)
        return category

    @staticmethod
    def _category_name(name: str) -> str:
        clean = normalized_name(name)
        if clean in _RESERVED_CATEGORY_NAMES:
            raise ValidationError("That category name is reserved.")
        return clean

    def rename_category(self, category_id: int, name: str) -> Category:
        with self._database.transaction() as session:
            category = session.categories.rename(category_id, self._category_name(name))
        return category

    def delete_category(self, category_id: int) -> None:
        with self._database.transaction() as session:
            session.categories.delete(category_id)

    def list_tags(self) -> list[str]:
        with self._database.connect() as session:
            return session.tags.list_names()
