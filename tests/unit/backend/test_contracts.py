from dataclasses import FrozenInstanceError, fields, replace
from inspect import signature
from pathlib import Path
from typing import get_args

import pytest

from cad_library.contracts import (
    CadLoaderPort,
    Category,
    ModelFormat,
    ModelMetadata,
    ModelRecord,
    ModelServicePort,
    SearchQuery,
)
from cad_library.exceptions import (
    CadLibraryError,
    CadParseError,
    DuplicateModelError,
    ModelNotFoundError,
    RepositoryError,
    StorageError,
    ValidationError,
)


def test_model_format_and_record_fields() -> None:
    assert get_args(ModelFormat) == ("step", "stl")
    assert tuple(field.name for field in fields(ModelRecord)) == (
        "id", "name", "format", "file_path", "thumbnail_path", "description",
        "category_id", "tags", "sha256", "size_bytes", "created_at", "updated_at",
    )


def test_metadata_and_search_defaults() -> None:
    assert ModelMetadata("Sphere") == ModelMetadata("Sphere", "", None, ())
    assert SearchQuery() == SearchQuery("", None, (), None)
    assert replace(ModelMetadata("Sphere"), tags=("sample",)).tags == ("sample",)


def test_data_contracts_are_frozen() -> None:
    for contract in (ModelRecord, Category, ModelMetadata, SearchQuery):
        assert contract.__dataclass_params__.frozen

    metadata = ModelMetadata("Sphere")
    with pytest.raises(FrozenInstanceError):
        setattr(metadata, "name", "Block")


def test_protocol_methods_and_signatures() -> None:
    assert {name for name in vars(ModelServicePort) if not name.startswith("_")} == {
        "import_model", "list_models", "get_model", "update_model", "delete_model",
        "resolve_model_path", "resolve_thumbnail_path", "set_thumbnail", "export_model",
        "list_categories", "create_category", "rename_category", "delete_category",
        "list_tags",
    }
    list_models = signature(ModelServicePort.list_models)
    assert list_models.parameters["query"].default == SearchQuery()
    assert list_models.return_annotation == list[ModelRecord]
    assert signature(ModelServicePort.import_model).parameters["source"].annotation is Path
    assert signature(ModelServicePort.resolve_thumbnail_path).return_annotation == Path | None
    cad_validate = signature(CadLoaderPort.validate)
    assert cad_validate.parameters["source"].annotation is Path
    assert cad_validate.return_annotation is None


def test_exception_hierarchy_and_duplicate_id() -> None:
    assert issubclass(CadLibraryError, Exception)
    for error_type in (
        ModelNotFoundError, DuplicateModelError, ValidationError,
        StorageError, RepositoryError, CadParseError,
    ):
        assert issubclass(error_type, CadLibraryError)
    with pytest.raises(CadLibraryError) as caught:
        raise DuplicateModelError(existing_id=42)

    assert isinstance(caught.value, DuplicateModelError)
    assert caught.value.existing_id == 42
