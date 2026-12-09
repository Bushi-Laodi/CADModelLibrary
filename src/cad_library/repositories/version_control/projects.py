"""SQL mapping for published projects, immutable commits and snapshots."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3

from cad_library.contracts import ChangeSummary, CommitRecord, SnapshotFile
from cad_library.exceptions import VersionControlError


@dataclass(frozen=True)
class Binding:
    repo_id: str
    name: str
    root_path: Path
    root_key: str
    created_at: str
    revision: int
    types: tuple[str, ...]
    head: CommitRecord


def _record(row: sqlite3.Row) -> CommitRecord:
    return CommitRecord(
        row["repo_id"], row["commit_id"], row["parent_commit_id"], row["version_number"],
        row["message"], row["created_at"], row["file_count"],
        ChangeSummary(row["added"], row["modified"], row["deleted"], row["unchanged"]),
    )


class Projects:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection

    def bound(self, root_key: str, *, excluding: str | None = None) -> bool:
        return self._db.execute(
            "SELECT 1 FROM projects WHERE root_key = ? AND repo_id IS NOT ?", (root_key, excluding),
        ).fetchone() is not None

    def rebind(self, expected: Binding, path: Path, root_key: str, now: str) -> Binding:
        if self.binding(expected.repo_id) != expected:
            raise VersionControlError("STALE_PREVIEW", "工程绑定、版本或文件类型已变化，请重新预览。")
        if self.bound(root_key, excluding=expected.repo_id):
            raise VersionControlError("ROOT_ALREADY_BOUND", "该目录已绑定其他工程。")
        self._db.execute(
            "UPDATE projects SET root_path = ?, root_key = ?, updated_at = ? WHERE repo_id = ?",
            (str(path), root_key, now, expected.repo_id),
        )
        return self.binding(expected.repo_id)

    def binding(self, repo_id: str) -> Binding:
        row = self._db.execute("SELECT * FROM projects WHERE repo_id = ?", (repo_id,)).fetchone()
        if row is None:
            raise VersionControlError("PROJECT_NOT_FOUND", "找不到指定工程。")
        types = tuple(item[0] for item in self._db.execute(
            "SELECT type_id FROM project_file_types WHERE repo_id = ? ORDER BY type_id", (repo_id,),
        ))
        if row["head_commit_id"] is None or not types:
            raise VersionControlError("REPOSITORY_CORRUPT", "工程缺少已发布版本或文件类型。")
        return Binding(
            repo_id, row["name"], Path(row["root_path"]), row["root_key"], row["created_at"],
            row["config_revision"], types, self.commit(repo_id, row["head_commit_id"]),
        )

    def bindings(self) -> list[Binding]:
        ids = [row[0] for row in self._db.execute("SELECT repo_id FROM projects ORDER BY name, repo_id")]
        return [self.binding(repo_id) for repo_id in ids]

    def bound_roots(self) -> tuple[tuple[Path, str], ...]:
        return tuple((Path(row[0]), row[1]) for row in self._db.execute(
            "SELECT root_path, root_key FROM projects"
        ))

    def commit(self, repo_id: str, commit_id: str) -> CommitRecord:
        row = self._db.execute(
            "SELECT * FROM commits WHERE repo_id = ? AND commit_id = ?", (repo_id, commit_id),
        ).fetchone()
        if row is None:
            raise VersionControlError("COMMIT_NOT_FOUND", "找不到指定工程的版本。")
        return _record(row)

    def history(self, repo_id: str) -> list[CommitRecord]:
        self.binding(repo_id)
        return [_record(row) for row in self._db.execute(
            "SELECT * FROM commits WHERE repo_id = ? ORDER BY version_number DESC", (repo_id,),
        )]

    def snapshot(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]:
        commit = self.commit(repo_id, commit_id)
        files = tuple(SnapshotFile(*row) for row in self._db.execute(
            """SELECT s.relative_path, s.sha256, o.size_bytes FROM snapshot_files AS s
               JOIN objects AS o ON o.repo_id = s.repo_id AND o.sha256 = s.sha256
               WHERE s.repo_id = ? AND s.commit_id = ? ORDER BY s.relative_path""",
            (repo_id, commit_id),
        ))
        if len(files) != commit.file_count:
            raise VersionControlError("REPOSITORY_CORRUPT", "版本的快照文件数量不一致。")
        return files

    def inspection(
        self, repo_id: str,
    ) -> tuple[str | None, tuple[CommitRecord, ...], tuple[tuple[str, str, str, int | None], ...]]:
        """Load raw relationships so corrupt references can be reported as findings."""
        project = self._db.execute(
            "SELECT head_commit_id FROM projects WHERE repo_id = ?", (repo_id,),
        ).fetchone()
        if project is None:
            raise VersionControlError("PROJECT_NOT_FOUND", "找不到指定工程。")
        commits = tuple(_record(row) for row in self._db.execute(
            "SELECT * FROM commits WHERE repo_id = ? ORDER BY version_number DESC", (repo_id,),
        ))
        rows = self._db.execute(
            """SELECT s.commit_id, s.relative_path, s.sha256, o.size_bytes FROM snapshot_files AS s
               LEFT JOIN objects AS o ON o.repo_id = s.repo_id AND o.sha256 = s.sha256
               WHERE s.repo_id = ? ORDER BY s.commit_id, s.relative_path""",
            (repo_id,),
        )
        references = tuple((row[0], row[1], row[2], row[3]) for row in rows)
        return project[0], commits, references

    def removals(self, repo_id: str, commit_id: str) -> dict[str, str]:
        return dict(self._db.execute(
            "SELECT relative_path, removal_reason FROM commit_removals WHERE repo_id = ? AND commit_id = ?",
            (repo_id, commit_id),
        ))

    def object_sizes(self, repo_id: str, hashes: set[str]) -> dict[str, int]:
        sizes = {}
        for digest in hashes:
            row = self._db.execute(
                "SELECT size_bytes FROM objects WHERE repo_id = ? AND sha256 = ?", (repo_id, digest),
            ).fetchone()
            if row is not None:
                sizes[digest] = row[0]
        return sizes

    def update_file_types(self, binding: Binding, types: tuple[str, ...], now: str) -> None:
        repo = binding.repo_id
        self._db.execute("DELETE FROM project_file_types WHERE repo_id = ?", (repo,))
        self._insert_types(repo, types)
        self._db.execute(
            "UPDATE projects SET config_revision = config_revision + 1, updated_at = ? WHERE repo_id = ?",
            (now, repo),
        )

    def create_v1(
        self, record: CommitRecord, name: str, root: Path, root_key: str,
        types: tuple[str, ...], snapshot: tuple[SnapshotFile, ...],
    ) -> None:
        repo, commit, now = record.repo_id, record.commit_id, record.created_at
        self._db.execute(
            """INSERT INTO projects(repo_id,name,root_path,root_key,created_at,updated_at)
               VALUES (?,?,?,?,?,?)""",
            (repo, name, str(root), root_key, now, now),
        )
        self._insert_types(repo, types)
        self._insert_version(record, snapshot, {file.sha256: file.size_bytes for file in snapshot})
        self._db.execute("UPDATE projects SET head_commit_id = ? WHERE repo_id = ?", (commit, repo))

    def append_version(
        self, binding: Binding, record: CommitRecord, snapshot: tuple[SnapshotFile, ...],
        new_objects: dict[str, int], removals: dict[str, str],
    ) -> None:
        if self.binding(binding.repo_id) != binding:
            raise VersionControlError("STALE_PREVIEW", "工程绑定、版本或文件类型已变化，请重新扫描。")
        self._insert_version(record, snapshot, new_objects)
        self._db.executemany(
            """INSERT INTO commit_removals(repo_id,commit_id,relative_path,removal_reason)
               VALUES (?,?,?,?)""",
            ((record.repo_id, record.commit_id, path, reason) for path, reason in removals.items()),
        )
        changed = self._db.execute(
            """UPDATE projects SET head_commit_id=?, updated_at=?
               WHERE repo_id=? AND head_commit_id=? AND config_revision=?""",
            (record.commit_id, record.created_at, binding.repo_id, binding.head.commit_id, binding.revision),
        ).rowcount
        if changed != 1:
            raise VersionControlError("STALE_PREVIEW", "工程版本已变化，请重新扫描。")

    def _insert_version(
        self, record: CommitRecord, snapshot: tuple[SnapshotFile, ...], objects: dict[str, int],
    ) -> None:
        repo, commit, now = record.repo_id, record.commit_id, record.created_at
        counts = record.changes
        self._db.execute(
            """INSERT INTO commits(repo_id,commit_id,parent_commit_id,version_number,message,created_at,
                   file_count,added,modified,deleted,unchanged)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (repo, commit, record.parent_commit_id, record.version_number, record.message, now,
             record.file_count, counts.added, counts.modified, counts.deleted, counts.unchanged),
        )
        self._db.executemany(
            "INSERT INTO objects(repo_id,sha256,size_bytes,created_at) VALUES (?,?,?,?)",
            ((repo, digest, size, now) for digest, size in objects.items()),
        )
        self._db.executemany(
            "INSERT INTO snapshot_files(repo_id,commit_id,relative_path,sha256) VALUES (?,?,?,?)",
            ((repo, commit, file.relative_path, file.sha256) for file in snapshot),
        )

    def _insert_types(self, repo_id: str, types: tuple[str, ...]) -> None:
        self._db.executemany(
            "INSERT INTO project_file_types(repo_id,type_id) VALUES (?,?)",
            ((repo_id, type_id) for type_id in types),
        )
