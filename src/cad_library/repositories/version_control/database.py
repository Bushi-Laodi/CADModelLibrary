"""Locked SQLite lifetime and independent transaction-scoped connections."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager
import sqlite3

from cad_library.config import VersionControlConfig
from cad_library.core.storage.version_control import windows
from cad_library.core.storage.version_control.paths import (
    directory_chain, initialize_layout, regular_file,
)
from cad_library.exceptions import VersionControlError
from cad_library.repositories.version_control.schema import (
    APPLICATION_ID, SCHEMA_VERSION, SCHEMA_V1, TABLES,
)


class VersionControlDatabase:
    """Keep the lifetime context open until the owner has drained all workers."""

    def __init__(self, config: VersionControlConfig) -> None:
        self._root = config.data_root
        self.path = self._root / "version_control.sqlite3"
        self._active = False

    @contextmanager
    def lifetime(self) -> Iterator["VersionControlDatabase"]:
        """Acquire the P6 instance lock and initialize before exposing the store."""
        if self._active:
            raise VersionControlError("REPOSITORY_BUSY", "The database lifetime is already active.")
        initialize_layout(self._root)
        lock_path = self._root / "locks" / "instance.lock"
        try:
            with directory_chain(lock_path.parent):
                regular_file(lock_path, missing_ok=True)
                with windows.instance_lock(lock_path):
                    self._initialize()
                    self._active = True
                    try:
                        yield self
                    finally:
                        self._active = False
        except OSError as exc:
            raise VersionControlError("STORAGE_ERROR", "Could not access the P6 data root.") from exc

    def _open(self, *, create: bool = False) -> sqlite3.Connection:
        for suffix in ("", "-journal", "-wal", "-shm"):
            regular_file(self.path.with_name(self.path.name + suffix), missing_ok=True)
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode={'rwc' if create else 'rw'}",
            uri=True, isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise VersionControlError("REPOSITORY_ERROR", "SQLite foreign keys are unavailable.")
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

    def _initialize(self) -> None:
        try:
            with closing(self._open(create=True)) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                identity = self._identity(connection)
                entries = dict(connection.execute(
                    "SELECT name, type FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
                ))
                tables = {name for name, kind in entries.items() if kind == "table"}
                if identity == (0, 0) and not entries:
                    for ddl in SCHEMA_V1:
                        connection.execute(ddl)
                    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif identity != (APPLICATION_ID, SCHEMA_VERSION):
                    raise VersionControlError("REPOSITORY_ERROR", "Unsupported P6 database identity or version.")
                elif not TABLES.issubset(tables) or entries.get("idx_snapshot_files_object") != "index":
                    raise VersionControlError("REPOSITORY_CORRUPT", "The P6 schema is incomplete.")
                if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise VersionControlError("REPOSITORY_CORRUPT", "The P6 database has invalid references.")
        except sqlite3.Error as exc:
            raise VersionControlError("REPOSITORY_ERROR", "Could not initialize the P6 database.") from exc

    @contextmanager
    def _unit(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if not self._active:
            raise VersionControlError("REPOSITORY_ERROR", "The P6 database is not open.")
        try:
            with closing(self._open()) as connection, connection:
                if self._identity(connection) != (APPLICATION_ID, SCHEMA_VERSION):
                    raise VersionControlError("REPOSITORY_ERROR", "The P6 database identity changed.")
                if not write:
                    connection.execute("PRAGMA query_only = ON")
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
        except (sqlite3.Error, OSError) as exc:
            raise VersionControlError("REPOSITORY_ERROR", "Could not complete the P6 work unit.") from exc

    def connect(self) -> AbstractContextManager[sqlite3.Connection]:
        """Open a read-only work unit with a fresh connection."""
        return self._unit(write=False)

    def transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        """Open a write work unit that commits on success and rolls back on failure."""
        return self._unit(write=True)
