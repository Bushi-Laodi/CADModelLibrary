"""SQLite schema version 1."""

SCHEMA_V1 = """
CREATE TABLE categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (id > 0),
    name TEXT COLLATE BINARY NOT NULL UNIQUE CHECK (
        typeof(name) = 'text' AND length(trim(name)) > 0 AND instr(name, char(0)) = 0
    )
);

CREATE TABLE tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (id > 0),
    name TEXT COLLATE BINARY NOT NULL UNIQUE CHECK (
        typeof(name) = 'text' AND length(trim(name)) > 0 AND instr(name, char(0)) = 0
    )
);

CREATE TABLE cad_models (
    id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (id > 0),
    name TEXT COLLATE BINARY NOT NULL CHECK (
        typeof(name) = 'text' AND length(trim(name)) > 0 AND instr(name, char(0)) = 0
    ),
    format TEXT COLLATE BINARY NOT NULL CHECK (
        typeof(format) = 'text' AND format IN ('step', 'stl')
    ),
    file_path TEXT COLLATE BINARY NOT NULL UNIQUE CHECK (
        typeof(file_path) = 'text'
        AND substr(file_path, 1, 7) = 'models/'
        AND length(file_path) > 7
        AND substr(file_path, -1, 1) <> '/'
        AND instr(file_path, char(0)) = 0
        AND instr(file_path, char(92)) = 0
        AND instr(file_path, ':') = 0
        AND instr('/' || file_path || '/', '//') = 0
        AND instr('/' || file_path || '/', '/./') = 0
        AND instr('/' || file_path || '/', '/../') = 0
    ),
    thumbnail_path TEXT COLLATE BINARY DEFAULT NULL UNIQUE CHECK (
        thumbnail_path IS NULL OR (
            typeof(thumbnail_path) = 'text'
            AND substr(thumbnail_path, 1, 11) = 'thumbnails/'
            AND length(thumbnail_path) > 11
            AND substr(thumbnail_path, -1, 1) <> '/'
            AND instr(thumbnail_path, char(0)) = 0
            AND instr(thumbnail_path, char(92)) = 0
            AND instr(thumbnail_path, ':') = 0
            AND instr('/' || thumbnail_path || '/', '//') = 0
            AND instr('/' || thumbnail_path || '/', '/./') = 0
            AND instr('/' || thumbnail_path || '/', '/../') = 0
        )
    ),
    description TEXT COLLATE BINARY NOT NULL DEFAULT '' CHECK (typeof(description) = 'text'),
    category_id INTEGER DEFAULT NULL CHECK (
        category_id IS NULL OR (typeof(category_id) = 'integer' AND category_id > 0)
    ),
    sha256 TEXT COLLATE BINARY NOT NULL UNIQUE CHECK (
        typeof(sha256) = 'text' AND instr(sha256, char(0)) = 0
        AND length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    size_bytes INTEGER NOT NULL CHECK (
        typeof(size_bytes) = 'integer' AND size_bytes >= 0
    ),
    created_at TEXT COLLATE BINARY NOT NULL CHECK (
        typeof(created_at) = 'text' AND length(created_at) = 27
        AND instr(created_at, char(0)) = 0
        AND created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    updated_at TEXT COLLATE BINARY NOT NULL CHECK (
        typeof(updated_at) = 'text' AND length(updated_at) = 27
        AND instr(updated_at, char(0)) = 0
        AND updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    CHECK (updated_at >= created_at),
    FOREIGN KEY (category_id) REFERENCES categories (id) ON DELETE SET NULL
);

CREATE TABLE model_tags (
    model_id INTEGER NOT NULL CHECK (typeof(model_id) = 'integer' AND model_id > 0),
    tag_id INTEGER NOT NULL CHECK (typeof(tag_id) = 'integer' AND tag_id > 0),
    PRIMARY KEY (model_id, tag_id),
    FOREIGN KEY (model_id) REFERENCES cad_models (id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags (id) ON DELETE CASCADE
);

CREATE INDEX idx_cad_models_updated_id ON cad_models (updated_at DESC, id DESC);
CREATE INDEX idx_cad_models_category_updated_id
    ON cad_models (category_id, updated_at DESC, id DESC);
CREATE INDEX idx_cad_models_format_updated_id
    ON cad_models (format, updated_at DESC, id DESC);
CREATE INDEX idx_model_tags_tag_model ON model_tags (tag_id, model_id);
"""
