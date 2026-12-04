"""The initial P6 schema and its database identity."""

APPLICATION_ID = 0x43415643
SCHEMA_VERSION = 1
TABLES = frozenset({
    "projects", "project_file_types", "commits", "objects", "snapshot_files",
    "commit_removals", "publish_operations", "publish_new_objects",
})

SCHEMA_V1 = (
    """CREATE TABLE projects (
        repo_id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        root_path TEXT NOT NULL,
        root_key TEXT NOT NULL UNIQUE,
        head_commit_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        config_revision INTEGER NOT NULL DEFAULT 0 CHECK (config_revision >= 0),
        FOREIGN KEY (repo_id, head_commit_id) REFERENCES commits (repo_id, commit_id)
    )""",
    """CREATE TABLE project_file_types (
        repo_id TEXT NOT NULL REFERENCES projects (repo_id),
        type_id TEXT NOT NULL CHECK (type_id IN ('step', 'stl')),
        PRIMARY KEY (repo_id, type_id)
    )""",
    """CREATE TABLE commits (
        repo_id TEXT NOT NULL REFERENCES projects (repo_id),
        commit_id TEXT NOT NULL,
        parent_commit_id TEXT,
        version_number INTEGER NOT NULL CHECK (version_number >= 1),
        message TEXT NOT NULL CHECK (length(trim(message)) > 0),
        created_at TEXT NOT NULL,
        file_count INTEGER NOT NULL CHECK (file_count >= 0),
        added INTEGER NOT NULL CHECK (added >= 0),
        modified INTEGER NOT NULL CHECK (modified >= 0),
        deleted INTEGER NOT NULL CHECK (deleted >= 0),
        unchanged INTEGER NOT NULL CHECK (unchanged >= 0),
        CHECK ((version_number = 1) = (parent_commit_id IS NULL)),
        CHECK (parent_commit_id IS NULL OR parent_commit_id <> commit_id),
        CHECK (file_count = added + modified + unchanged),
        PRIMARY KEY (repo_id, commit_id),
        UNIQUE (repo_id, version_number),
        FOREIGN KEY (repo_id, parent_commit_id) REFERENCES commits (repo_id, commit_id)
    )""",
    """CREATE TABLE objects (
        repo_id TEXT NOT NULL REFERENCES projects (repo_id),
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        created_at TEXT NOT NULL,
        PRIMARY KEY (repo_id, sha256)
    )""",
    """CREATE TABLE snapshot_files (
        repo_id TEXT NOT NULL,
        commit_id TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        PRIMARY KEY (repo_id, commit_id, relative_path),
        FOREIGN KEY (repo_id, commit_id) REFERENCES commits (repo_id, commit_id),
        FOREIGN KEY (repo_id, sha256) REFERENCES objects (repo_id, sha256)
    )""",
    """CREATE INDEX idx_snapshot_files_object ON snapshot_files (repo_id, sha256)""",
    """CREATE TABLE commit_removals (
        repo_id TEXT NOT NULL,
        commit_id TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        removal_reason TEXT NOT NULL CHECK (
            removal_reason IN ('MISSING_FROM_WORKSPACE', 'TRACKING_DISABLED')
        ),
        PRIMARY KEY (repo_id, commit_id, relative_path),
        FOREIGN KEY (repo_id, commit_id) REFERENCES commits (repo_id, commit_id)
    )""",
    """CREATE TABLE publish_operations (
        operation_id TEXT PRIMARY KEY NOT NULL,
        repo_id TEXT NOT NULL,
        operation_type TEXT NOT NULL CHECK (operation_type IN ('register', 'commit')),
        expected_head TEXT,
        target_commit_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('PREPARED', 'COMMITTED')),
        created_at TEXT NOT NULL,
        UNIQUE (repo_id, target_commit_id)
    )""",
    """CREATE TABLE publish_new_objects (
        operation_id TEXT NOT NULL REFERENCES publish_operations (operation_id),
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        staged_file_id TEXT NOT NULL,
        PRIMARY KEY (operation_id, sha256)
    )""",
)
