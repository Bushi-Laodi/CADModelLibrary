"""Frozen data and service interfaces shared by the backend and frontend."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

ModelFormat = Literal['step', 'stl']


@dataclass(frozen=True)
class ModelRecord:
    id: int
    name: str
    format: ModelFormat
    file_path: str
    thumbnail_path: str | None
    description: str
    category_id: int | None
    tags: tuple[str, ...]
    sha256: str
    size_bytes: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Category:
    id: int
    name: str


@dataclass(frozen=True)
class ModelMetadata:
    name: str
    description: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchQuery:
    keyword: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()
    format: ModelFormat | None = None


class ModelServicePort(Protocol):
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord: ...
    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]: ...
    def get_model(self, model_id: int) -> ModelRecord: ...
    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord: ...
    def delete_model(self, model_id: int) -> None: ...
    def resolve_model_path(self, model_id: int) -> Path: ...
    def resolve_thumbnail_path(self, model_id: int) -> Path | None: ...
    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord: ...
    def export_model(self, model_id: int, destination: Path) -> Path: ...
    def list_categories(self) -> list[Category]: ...
    def create_category(self, name: str) -> Category: ...
    def list_tags(self) -> list[str]: ...


class CadLoaderPort(Protocol):
    def validate(self, source: Path) -> None: ...
