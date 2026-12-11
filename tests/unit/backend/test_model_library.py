from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from inspect import signature
from pathlib import Path
import sqlite3
from threading import Barrier

from PIL import Image
import pytest

from cad_library.config import LibraryConfig
from cad_library.contracts import ModelMetadata, ModelServicePort, SearchQuery
from cad_library.exceptions import (
    CadParseError, DuplicateModelError, ModelNotFoundError, RepositoryError,
    StorageError, ValidationError,
)
from cad_library.repositories.database import Database
from cad_library.repositories.records import Session
from cad_library.services.model_service import ModelService


class StubCadLoader:
    def validate(self, source: Path) -> None:
        assert source.parent.parent.name == "work"
        assert source.suffix in (".step", ".stl")
        if source.read_bytes() == b"bad CAD":
            raise CadParseError("CAD parsing failed.")


@pytest.fixture
def library(tmp_path: Path) -> tuple[ModelService, Database, LibraryConfig]:
    config = LibraryConfig.for_workspace(tmp_path)
    database = Database(config.data_root)
    database.initialize()
    return ModelService(config, database, StubCadLoader()), database, config


def write_source(root: Path, name: str, content: bytes) -> Path:
    source = root / name
    source.write_bytes(content)
    return source


def write_png(path: Path, color: str) -> Path:
    with Image.new("RGB", (3, 3), color) as image:
        image.save(path, "PNG")
    return path


def reject_commit(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    transaction = database.transaction

    @contextmanager
    def rejected() -> Iterator[Session]:
        with transaction() as session:
            yield session
            raise RepositoryError("Simulated transaction failure.")

    monkeypatch.setattr(database, "transaction", rejected)


def test_public_signatures() -> None:
    for name, method in vars(ModelServicePort).items():
        if not name.startswith("_"):
            assert signature(getattr(ModelService, name)) == signature(method)


def test_work_units_and_repeatable_initialization(
    library: tuple[ModelService, Database, LibraryConfig],
) -> None:
    service, database, _ = library
    category = service.create_category(" parts ")
    database.initialize()
    with database.connect() as session:
        assert session.categories.list_all() == [category]
        with pytest.raises(RepositoryError):
            session.categories.create("forbidden")
    with pytest.raises(RepositoryError):
        session.categories.list_all()
    with pytest.raises(RepositoryError), database.transaction() as write:
        write.categories.create("rolled back")
        with pytest.raises(ValidationError):
            write.categories.create("parts")
    assert service.list_categories() == [category]


def test_initialization_does_not_adopt_unrelated_database(tmp_path: Path) -> None:
    database = Database(LibraryConfig.for_workspace(tmp_path).data_root)
    database.path.parent.mkdir(parents=True)
    connection = sqlite3.connect(database.path)
    try:
        # The underscore in SQL LIKE 'sqlite_%' used to hide this user table.
        connection.execute("CREATE TABLE sqliteArchive (name TEXT)")
        connection.execute("INSERT INTO sqliteArchive VALUES ('existing data')")
        connection.commit()
        with pytest.raises(RepositoryError):
            database.initialize()
        assert connection.execute("PRAGMA application_id").fetchone() == (0,)
        assert connection.execute("PRAGMA user_version").fetchone() == (0,)
        assert connection.execute("SELECT name FROM sqliteArchive").fetchall() == [
            ("existing data",)
        ]
        assert connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == [
            ("sqliteArchive",)
        ]
    finally:
        connection.close()


def test_import_search_update_delete_and_reopen(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, config = library
    category = service.create_category("Structures")
    source = write_source(tmp_path, "input.STP", b"model A")
    record = service.import_model(
        source, ModelMetadata("  Straße %  ", "beam", category.id, ("steel", " large ", "steel"))
    )
    other = service.import_model(
        write_source(tmp_path, "other.stl", b"model B"), ModelMetadata("Street", "beam", tags=("steel",))
    )
    assert record.format == "step"
    assert record.name == "Straße %"
    assert record.tags == ("large", "steel")
    assert record.file_path.startswith("models/") and "\\" not in record.file_path
    assert service.list_models(SearchQuery("STRASSE %", category.id, ("steel", "large", "steel"), "step")) == [record]
    assert service.list_models(SearchQuery(tags=("steel", "missing"))) == []
    assert service.list_models(SearchQuery(keyword="BEAM", format="stl")) == [other]
    assert service.list_models(SearchQuery(keyword="%")) == [record]

    edited = service.update_model(record.id, ModelMetadata("Updated", tags=("steel", "painted")))
    assert edited.tags == ("painted", "steel")
    assert edited.category_id is None
    assert edited.file_path == record.file_path and edited.sha256 == record.sha256
    reopened = ModelService(config, Database(config.data_root), StubCadLoader())
    assert reopened.get_model(record.id) == edited

    managed = service.resolve_model_path(record.id)
    service.delete_model(record.id)
    assert source.read_bytes() == b"model A" and not managed.exists()
    assert service.list_tags() == ["large", "painted", "steel"]
    with pytest.raises(ModelNotFoundError):
        service.get_model(record.id)


def test_duplicate_and_validation_leave_files_unchanged(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, config = library
    good = write_source(tmp_path, "good.step", b"valid CAD")
    duplicate = write_source(tmp_path, "same.stl", b"valid CAD")
    bad = write_source(tmp_path, "bad.step", b"bad CAD")
    record = service.import_model(good, ModelMetadata("One"))
    with pytest.raises(DuplicateModelError) as caught:
        service.import_model(duplicate, ModelMetadata("Two"))
    assert caught.value.existing_id == record.id
    with pytest.raises(CadParseError):
        service.import_model(bad, ModelMetadata("Bad"))
    with pytest.raises(ValidationError):
        service.import_model(write_source(tmp_path, "other.stl", b"other CAD"), ModelMetadata("Other", category_id=999))
    assert bad.read_bytes() == b"bad CAD"
    assert service.list_models() == [record]
    assert not list((config.staging_dir / "work").iterdir())
    assert list((config.data_root / "models").iterdir()) == [service.resolve_model_path(record.id)]


def test_shared_service_two_workers_deduplicate(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, _ = library
    source = write_source(tmp_path, "one.stl", b"same bytes")
    start = Barrier(2, timeout=10)

    def attempt() -> tuple[str, int]:
        start.wait()
        try:
            return "created", service.import_model(source, ModelMetadata("Model")).id
        except DuplicateModelError as exc:
            return "duplicate", exc.existing_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(attempt), pool.submit(attempt)]]
    assert {status for status, _ in results} == {"created", "duplicate"}
    assert {model_id for _, model_id in results} == {service.list_models()[0].id}


def test_shared_service_concurrent_readers(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, database, _ = library
    record = service.import_model(
        write_source(tmp_path, "read.stl", b"model"), ModelMetadata("Beam", tags=("steel",))
    )
    connect = database.connect
    readers = Barrier(4, timeout=10)

    @contextmanager
    def overlapping_read() -> Iterator[Session]:
        with connect() as session:
            readers.wait()
            yield session

    monkeypatch.setattr(database, "connect", overlapping_read)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(service.list_models, SearchQuery(keyword="beam", tags=("steel",)))
            for _ in range(4)
        ]
        assert [future.result(timeout=15) for future in futures] == [[record]] * 4


def test_shared_service_serializes_concurrent_writers(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, _ = library
    records = [
        service.import_model(
            write_source(tmp_path, f"{index}.stl", f"model {index}".encode()),
            ModelMetadata(f"Before {index}", tags=("old",)),
        )
        for index in range(4)
    ]
    writers = Barrier(4, timeout=10)

    def update(index: int) -> None:
        writers.wait()
        service.update_model(
            records[index].id, ModelMetadata(f"After {index}", tags=("shared", f"tag-{index}"))
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(update, index) for index in range(4)]
        for future in futures:
            future.result(timeout=15)

    by_id = {record.id: record for record in service.list_models(SearchQuery(tags=("shared",)))}
    assert len(by_id) == 4
    for index, original in enumerate(records):
        updated = by_id[original.id]
        assert updated.name == f"After {index}"
        assert updated.tags == ("shared", f"tag-{index}")
        assert updated.sha256 == original.sha256
    assert service.list_tags().count("shared") == 1


def test_missing_model_id_is_reported_without_side_effects(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, config = library
    missing = 123
    png = write_png(tmp_path / "thumbnail.png", "red")
    exported = tmp_path / "export.stl"

    with pytest.raises(ModelNotFoundError):
        service.update_model(missing, ModelMetadata("Missing", tags=("unused",)))
    with pytest.raises(ModelNotFoundError):
        service.delete_model(missing)
    with pytest.raises(ModelNotFoundError):
        service.resolve_model_path(missing)
    with pytest.raises(ModelNotFoundError):
        service.resolve_thumbnail_path(missing)
    with pytest.raises(ModelNotFoundError):
        service.set_thumbnail(missing, png)
    with pytest.raises(ModelNotFoundError):
        service.export_model(missing, exported)

    assert service.list_models() == []
    assert service.list_tags() == []
    assert png.exists() and not exported.exists()
    assert not list((config.staging_dir / "work").iterdir())


def test_delete_allows_missing_managed_model_file(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, _ = library
    source = write_source(tmp_path, "input.stl", b"model")
    record = service.import_model(source, ModelMetadata("Model"))
    service.set_thumbnail(record.id, write_png(tmp_path / "thumbnail.png", "blue"))
    thumbnail = service.resolve_thumbnail_path(record.id)
    assert thumbnail is not None
    service.resolve_model_path(record.id).unlink()

    service.delete_model(record.id)

    assert service.list_models() == []
    assert not thumbnail.exists()
    assert source.read_bytes() == b"model"


def test_export_and_thumbnail_registration(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, _ = library
    source = write_source(tmp_path, "input.stl", b"solid data")
    record = service.import_model(source, ModelMetadata("Model"))
    assert service.resolve_thumbnail_path(record.id) is None
    target = tmp_path / "export.stl"
    assert service.export_model(record.id, target) == target
    assert target.read_bytes() == source.read_bytes()
    with pytest.raises(StorageError):
        service.export_model(record.id, target)
    assert target.read_bytes() == b"solid data"

    first = write_png(tmp_path / "first.png", "red")
    second = write_png(tmp_path / "second.png", "blue")
    first_record = service.set_thumbnail(record.id, first)
    old_path = service.resolve_thumbnail_path(record.id)
    assert old_path is not None and old_path != first and old_path.read_bytes() == first.read_bytes()
    second_record = service.set_thumbnail(record.id, second)
    new_path = service.resolve_thumbnail_path(record.id)
    assert second_record.thumbnail_path != first_record.thumbnail_path
    assert new_path is not None and new_path.read_bytes() == second.read_bytes()
    assert not old_path.exists()
    service.delete_model(record.id)
    assert not new_path.exists() and source.exists() and first.exists() and second.exists()


def test_file_operations_roll_back_without_losing_originals(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, database, config = library
    source = write_source(tmp_path, "keep.stl", b"keep")
    old = write_png(tmp_path / "old.png", "red")
    new = write_png(tmp_path / "new.png", "blue")
    record = service.import_model(source, ModelMetadata("Keep"))
    service.set_thumbnail(record.id, old)
    old_path = service.resolve_thumbnail_path(record.id)
    managed = service.resolve_model_path(record.id)
    new_source = write_source(tmp_path, "new.stl", b"new")
    with pytest.raises(ValidationError):
        service.set_thumbnail(record.id, write_source(tmp_path, "bad.png", b"not PNG"))

    reject_commit(database, monkeypatch)
    with pytest.raises(RepositoryError):
        service.set_thumbnail(record.id, new)
    with pytest.raises(RepositoryError):
        service.delete_model(record.id)
    with pytest.raises(RepositoryError):
        service.import_model(new_source, ModelMetadata("New", tags=("uncommitted",)))

    assert service.resolve_thumbnail_path(record.id) == old_path
    assert old_path is not None and old_path.read_bytes() == old.read_bytes()
    assert managed.read_bytes() == source.read_bytes() == b"keep"
    assert new_source.read_bytes() == b"new"
    assert list((config.data_root / "models").iterdir()) == [managed]
    assert list((config.data_root / "thumbnails").iterdir()) == [old_path]
    assert service.list_tags() == []
    assert not list((config.staging_dir / "work").iterdir())


def test_repository_classification_and_tag_lifecycle(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, database, _ = library
    category = service.create_category("Original")
    record = service.import_model(
        write_source(tmp_path, "one.stl", b"one"),
        ModelMetadata("One", category_id=category.id, tags=("initial",)),
    )
    with database.transaction() as session:
        assert session.categories.rename(category.id, "Renamed").name == "Renamed"
        tag_id = session.tags.get_or_create_ids(("initial",))["initial"]
        assert session.tags.rename(tag_id, "updated") == "updated"
    assert service.get_model(record.id).tags == ("updated",)
    with database.transaction() as session:
        session.categories.delete(category.id)
        session.tags.delete(tag_id)
    result = service.get_model(record.id)
    assert result.category_id is None and result.tags == ()
    assert service.resolve_model_path(record.id).read_bytes() == b"one"


def test_category_service_rename_delete_preserves_model_files(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, _, _ = library
    category = service.create_category("Original")
    record = service.import_model(
        write_source(tmp_path, "one.stl", b"one"),
        ModelMetadata("One", category_id=category.id, tags=("retained",)),
    )
    thumbnail_source = write_png(tmp_path / "thumbnail.png", "blue")
    service.set_thumbnail(record.id, thumbnail_source)
    model_path = service.resolve_model_path(record.id)
    thumbnail_path = service.resolve_thumbnail_path(record.id)

    renamed = service.rename_category(category.id, " Renamed ")
    assert renamed == type(category)(category.id, "Renamed")
    assert service.get_model(record.id).category_id == category.id

    service.delete_category(category.id)

    retained = service.get_model(record.id)
    assert retained.category_id is None
    assert retained.tags == ("retained",)
    assert model_path.read_bytes() == b"one"
    assert thumbnail_path is not None and thumbnail_path.exists()


@pytest.mark.parametrize("name", ["全部模型", " 未分类 "])
def test_reserved_category_names_are_rejected(
    library: tuple[ModelService, Database, LibraryConfig], name: str,
) -> None:
    service, _, _ = library
    with pytest.raises(ValidationError):
        service.create_category(name)
    category = service.create_category("Allowed")
    with pytest.raises(ValidationError):
        service.rename_category(category.id, name)


def test_category_service_reports_invalid_ids_and_name_conflicts(
    library: tuple[ModelService, Database, LibraryConfig],
) -> None:
    service, _, _ = library
    first = service.create_category("First")
    service.create_category("Second")
    with pytest.raises(ValidationError):
        service.rename_category(first.id, "Second")
    with pytest.raises(ValidationError):
        service.rename_category(999, "Missing")
    with pytest.raises(ValidationError):
        service.delete_category(999)


def test_unique_digest_is_enforced_at_insert(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
) -> None:
    service, database, _ = library
    record = service.import_model(
        write_source(tmp_path, "one.stl", b"one"), ModelMetadata("One")
    )
    with pytest.raises(DuplicateModelError) as caught, database.transaction() as session:
        session.models.insert(
            name="Two", description="", category_id=None, tag_ids=(), format="stl",
            file_path="models/distinct.stl", sha256=record.sha256,
            size_bytes=record.size_bytes, created_at=record.created_at,
        )
    assert caught.value.existing_id == record.id
    assert service.list_models() == [record]


def test_commit_response_failure_keeps_referenced_file(
    library: tuple[ModelService, Database, LibraryConfig], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, database, _ = library
    transaction = database.transaction

    @contextmanager
    def reported_failure() -> Iterator[Session]:
        with transaction() as session:
            yield session
        raise RepositoryError("Simulated failure after a successful commit.")

    monkeypatch.setattr(database, "transaction", reported_failure)
    source = write_source(tmp_path, "input.stl", b"model")
    with pytest.raises(RepositoryError):
        service.import_model(source, ModelMetadata("Retain"))
    [record] = service.list_models()
    assert service.resolve_model_path(record.id).read_bytes() == source.read_bytes()
