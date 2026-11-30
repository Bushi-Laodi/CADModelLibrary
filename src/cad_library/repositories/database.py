"""Worktree-local SQLite initialization and connection scopes."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from cad_library.exceptions import RepositoryError
from cad_library.repositories.records import Session
from cad_library.repositories.schema import SCHEMA_V1

APPLICATION_ID = 0x4341444C
SCHEMA_VERSION = 1


class Database:
    def __init__(self, data_root: Path, *, busy_timeout_ms: int = 3000) -> None:
        self.path = data_root.resolve() / "database" / "library.sqlite3"
        if not 0 <= busy_timeout_ms <= 2_147_483_647:
            raise ValueError("Invalid SQLite busy timeout.")
        self._timeout = busy_timeout_ms / 1000

    def _open(self, *, create: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode={'rwc' if create else 'rw'}",
            uri=True,
            isolation_level=None,
            timeout=self._timeout,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.create_function("casefold", 1, str.casefold, deterministic=True)
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RepositoryError("SQLite foreign keys could not be enabled.")
        except BaseException:
            connection.close()
            raise
        return connection

    @staticmethod
    def _identity(connection: sqlite3.Connection) -> tuple[int, int]:
        return (
            connection.execute("PRAGMA application_id").fetchone()[0],
            connection.execute("PRAGMA user_version").fetchone()[0],
        )

    def initialize(self) -> None:
        """Create schema version 1 or validate the existing library."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self._open(create=True)
            try:
                connection.execute("BEGIN IMMEDIATE")
                identity = self._identity(connection)
                existing = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
                    )
                }
                if identity == (0, 0) and not existing:
                    for statement in SCHEMA_V1.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif identity != (APPLICATION_ID, SCHEMA_VERSION) or not {
                    "cad_models", "categories", "tags", "model_tags",
                    "idx_cad_models_updated_id", "idx_cad_models_category_updated_id",
                    "idx_cad_models_format_updated_id", "idx_model_tags_tag_model",
                }.issubset(existing):
                    raise RepositoryError("Unsupported or incomplete model database.")
                if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RepositoryError("The model database has invalid references.")
                connection.commit()
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            raise RepositoryError("Could not initialize the model database.") from exc

    @contextmanager
    def _session(self, *, write: bool) -> Iterator[Session]:
        try:
            connection = self._open()
            try:
                if not write:
                    connection.execute("PRAGMA query_only = ON")
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if self._identity(connection) != (APPLICATION_ID, SCHEMA_VERSION):
                    raise RepositoryError("The model database is not initialized.")
                session = Session(connection, writable=write)
                try:
                    yield session
                    if session.failed:
                        raise RepositoryError("The work unit was rolled back after an error.")
                    if write:
                        connection.commit()
                    else:
                        connection.rollback()
                except BaseException as error:
                    if connection.in_transaction:
                        try:
                            connection.rollback()
                        except sqlite3.Error:
                            error.add_note("Explicit database rollback failed; the connection was closed.")
                    raise
                finally:
                    session.active = False
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise RepositoryError("Could not complete the database work unit.") from exc

    @contextmanager
    def connect(self) -> Iterator[Session]:
        with self._session(write=False) as session:
            yield session

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self._session(write=True) as session:
            yield session
