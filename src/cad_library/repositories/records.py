"""SQLite repositories bound to one read or write work unit."""

from collections.abc import Callable, Sequence
from functools import wraps
import sqlite3
from typing import Concatenate, ParamSpec, TypeVar, cast

from cad_library.contracts import Category, ModelFormat, ModelRecord, SearchQuery
from cad_library.exceptions import (
    DuplicateModelError,
    ModelNotFoundError,
    RepositoryError,
    ValidationError,
)

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T", bound="_Repository")


def _write(method: Callable[Concatenate[T, P], R]) -> Callable[Concatenate[T, P], R]:
    @wraps(method)
    def wrapped(repository: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        session = repository._session
        if not session.active or not session.writable or session.failed:
            raise RepositoryError("An active write work unit is required.")
        try:
            return method(repository, *args, **kwargs)
        except BaseException:
            session.failed = True
            raise

    return wrapped


class Session:
    def __init__(self, connection: sqlite3.Connection, *, writable: bool) -> None:
        self._connection = connection
        self.writable = writable
        self.active = True
        self.failed = False
        self.models = ModelRepository(self)
        self.categories = CategoryRepository(self)
        self.tags = TagRepository(self)


class _Repository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def _execute(self, sql: str, values: Sequence[object] = ()) -> sqlite3.Cursor:
        if not self._session.active or self._session.failed:
            raise RepositoryError("The database work unit is inactive.")
        try:
            return self._session._connection.execute(sql, values)
        except sqlite3.Error as exc:
            raise RepositoryError("The database operation failed.") from exc


def require_id(value: int) -> None:
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValidationError("Expected a positive database identifier.")


def normalized_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValidationError("A nonempty name is required.")
    return value.strip()


class ModelRepository(_Repository):
    def _records(self, rows: Sequence[sqlite3.Row]) -> list[ModelRecord]:
        attached: dict[int, list[str]] = {row["id"]: [] for row in rows}
        ids = tuple(attached)
        for start in range(0, len(ids), 400):
            batch = ids[start:start + 400]
            placeholders = ", ".join("?" for _ in batch)
            for row in self._execute(
                f"""SELECT mt.model_id, t.name
                FROM model_tags AS mt JOIN tags AS t ON t.id = mt.tag_id
                WHERE mt.model_id IN ({placeholders}) ORDER BY t.name COLLATE BINARY""",
                batch,
            ):
                attached[row["model_id"]].append(row["name"])
        return [
            ModelRecord(
                id=row["id"], name=row["name"], format=cast(ModelFormat, row["format"]),
                file_path=row["file_path"], thumbnail_path=row["thumbnail_path"],
                description=row["description"], category_id=row["category_id"],
                tags=tuple(attached[row["id"]]), sha256=row["sha256"],
                size_bytes=row["size_bytes"], created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def get_by_id(self, model_id: int) -> ModelRecord | None:
        require_id(model_id)
        records = self._records(
            self._execute("SELECT * FROM cad_models WHERE id = ?", (model_id,)).fetchall()
        )
        return records[0] if records else None

    def _required(self, model_id: int) -> ModelRecord:
        record = self.get_by_id(model_id)
        if record is None:
            raise ModelNotFoundError("The model does not exist.")
        return record

    def find_by_sha256(self, sha256: str) -> ModelRecord | None:
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValidationError("Invalid SHA-256 digest.")
        records = self._records(
            self._execute("SELECT * FROM cad_models WHERE sha256 = ?", (sha256,)).fetchall()
        )
        return records[0] if records else None

    def search(self, query: SearchQuery) -> list[ModelRecord]:
        conditions: list[str] = []
        values: list[object] = []
        if not isinstance(query.keyword, str):
            raise ValidationError("The search keyword must be text.")
        if query.keyword:
            conditions.append("(instr(casefold(name), ?) > 0 OR instr(casefold(description), ?) > 0)")
            values.extend((query.keyword.casefold(), query.keyword.casefold()))
        if query.category_id is not None:
            require_id(query.category_id)
            conditions.append("category_id = ?")
            values.append(query.category_id)
        if query.format is not None:
            if query.format not in ("step", "stl"):
                raise ValidationError("Unsupported model format.")
            conditions.append("format = ?")
            values.append(query.format)
        if not isinstance(query.tags, tuple):
            raise ValidationError("Search tags must be a tuple of names.")
        wanted = {normalized_name(name) for name in query.tags}
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = self._execute(
            f"SELECT * FROM cad_models{where} ORDER BY updated_at DESC, id DESC", values
        ).fetchall()
        return [record for record in self._records(rows) if wanted.issubset(record.tags)]

    def _replace_tags(self, model_id: int, tag_ids: tuple[int, ...]) -> None:
        self._execute("DELETE FROM model_tags WHERE model_id = ?", (model_id,))
        try:
            self._session._connection.executemany(
                "INSERT INTO model_tags(model_id, tag_id) VALUES (?, ?)",
                ((model_id, tag_id) for tag_id in dict.fromkeys(tag_ids)),
            )
        except sqlite3.Error as exc:
            raise RepositoryError("Could not update the model tags.") from exc

    @_write
    def insert(
        self, *, name: str, description: str, category_id: int | None,
        tag_ids: tuple[int, ...], format: ModelFormat, file_path: str,
        sha256: str, size_bytes: int, created_at: str,
    ) -> ModelRecord:
        cursor = self._execute(
            """INSERT INTO cad_models
            (name, description, category_id, format, file_path, sha256, size_bytes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING""",
            (normalized_name(name), description, category_id, format, file_path,
             sha256, size_bytes, created_at, created_at),
        )
        if cursor.rowcount == 0:
            existing = self.find_by_sha256(sha256)
            if existing is None:
                raise RepositoryError("Could not identify the duplicate model.")
            raise DuplicateModelError(existing.id)
        model_id = cursor.lastrowid
        if model_id is None:
            raise RepositoryError("No identifier was assigned to the model.")
        self._replace_tags(model_id, tag_ids)
        return self._required(model_id)

    @_write
    def update_metadata(
        self, model_id: int, *, name: str, description: str,
        category_id: int | None, tag_ids: tuple[int, ...], updated_at: str,
    ) -> ModelRecord:
        require_id(model_id)
        cursor = self._execute(
            """UPDATE cad_models SET name = ?, description = ?, category_id = ?, updated_at = ?
            WHERE id = ?""",
            (normalized_name(name), description, category_id, updated_at, model_id),
        )
        if cursor.rowcount == 0:
            raise ModelNotFoundError("The model does not exist.")
        self._replace_tags(model_id, tag_ids)
        return self._required(model_id)

    @_write
    def delete(self, model_id: int) -> None:
        require_id(model_id)
        if self._execute("DELETE FROM cad_models WHERE id = ?", (model_id,)).rowcount == 0:
            raise ModelNotFoundError("The model does not exist.")

    @_write
    def update_thumbnail_path(self, model_id: int, thumbnail_path: str) -> ModelRecord:
        require_id(model_id)
        cursor = self._execute(
            "UPDATE cad_models SET thumbnail_path = ? WHERE id = ?", (thumbnail_path, model_id)
        )
        if cursor.rowcount == 0:
            raise ModelNotFoundError("The model does not exist.")
        return self._required(model_id)


class CategoryRepository(_Repository):
    def list_all(self) -> list[Category]:
        return [
            Category(row["id"], row["name"])
            for row in self._execute("SELECT id, name FROM categories ORDER BY name COLLATE BINARY")
        ]

    def get_by_id(self, category_id: int) -> Category | None:
        require_id(category_id)
        row = self._execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
        return Category(category_id, row["name"]) if row else None

    @_write
    def create(self, name: str) -> Category:
        name = normalized_name(name)
        cursor = self._execute(
            "INSERT INTO categories(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,)
        )
        if cursor.rowcount == 0:
            raise ValidationError("A category with that name already exists.")
        if cursor.lastrowid is None:
            raise RepositoryError("No identifier was assigned to the category.")
        return Category(cursor.lastrowid, name)

    @_write
    def rename(self, category_id: int, name: str) -> Category:
        _rename(self, "categories", category_id, name)
        return Category(category_id, normalized_name(name))

    @_write
    def delete(self, category_id: int) -> None:
        _delete_named(self, "categories", category_id)


class TagRepository(_Repository):
    def list_names(self) -> list[str]:
        return [row[0] for row in self._execute("SELECT name FROM tags ORDER BY name COLLATE BINARY")]

    @_write
    def get_or_create_ids(self, names: tuple[str, ...]) -> dict[str, int]:
        ids: dict[str, int] = {}
        for name in dict.fromkeys(normalized_name(value) for value in names):
            self._execute("INSERT INTO tags(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,))
            row = self._execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise RepositoryError("Could not resolve a tag identifier.")
            ids[name] = row[0]
        return ids

    @_write
    def rename(self, tag_id: int, name: str) -> str:
        return _rename(self, "tags", tag_id, name)

    @_write
    def delete(self, tag_id: int) -> None:
        _delete_named(self, "tags", tag_id)


def _rename(repository: _Repository, table: str, record_id: int, name: str) -> str:
    # Table names come only from the category and tag methods above.
    require_id(record_id)
    name = normalized_name(name)
    matching = repository._execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone()
    if matching is not None and matching[0] != record_id:
        raise ValidationError("That name is already in use.")
    cursor = repository._execute(f"UPDATE {table} SET name = ? WHERE id = ?", (name, record_id))
    if cursor.rowcount == 0:
        raise ValidationError("The record to rename does not exist.")
    return name


def _delete_named(repository: _Repository, table: str, record_id: int) -> None:
    require_id(record_id)
    if repository._execute(f"DELETE FROM {table} WHERE id = ?", (record_id,)).rowcount == 0:
        raise ValidationError("The record to delete does not exist.")
