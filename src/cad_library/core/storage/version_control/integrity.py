"""Read-only checks of historical metadata and its referenced objects."""

from collections import Counter

from cad_library.contracts import CommitRecord, TaskContext, TaskProgress, VerificationIssue, VerifyReport
from cad_library.core.storage.version_control.hashing import check_cancelled
from cad_library.core.storage.version_control.object_store import ObjectStore
from cad_library.core.storage.version_control.workspace import ChunkCancellation
from cad_library.exceptions import VersionControlError


def verify_history(
    store: ObjectStore, repo_id: str, head: str | None, commits: tuple[CommitRecord, ...],
    references: tuple[tuple[str, str, str, int | None], ...], task: TaskContext,
) -> VerifyReport:
    issues: list[VerificationIssue] = []
    task.report_progress(TaskProgress("检查版本关系", 0, None, "files"))
    by_id = {item.commit_id: item for item in commits}
    if head not in by_id:
        issues.append(VerificationIssue("HEAD_INVALID", "工程 HEAD 未指向有效版本。", head, None, None))

    reached: set[str] = set()
    current = head
    while current is not None and current in by_id:
        check_cancelled(task)
        if current in reached:
            issues.append(VerificationIssue("PARENT_CYCLE", "版本父链存在循环。", current, None, None))
            break
        reached.add(current)
        current = by_id[current].parent_commit_id

    counts: Counter[str] = Counter()
    objects: dict[str, tuple[str, str, int]] = {}
    for commit_id, path, digest, size in references:
        check_cancelled(task)
        counts[commit_id] += 1
        if commit_id not in by_id:
            issues.append(VerificationIssue("SNAPSHOT_COMMIT_MISSING", "快照所引用的版本不存在。", commit_id, path, digest))
        if size is None:
            issues.append(VerificationIssue("OBJECT_REFERENCE_MISSING", "快照引用缺少对象记录。", commit_id, path, digest))
        else:
            objects.setdefault(digest, (commit_id, path, size))

    for item in commits:
        check_cancelled(task)
        parent = by_id.get(item.parent_commit_id) if item.parent_commit_id is not None else None
        if (
            (item.parent_commit_id is None and item.version_number != 1)
            or (item.parent_commit_id is not None and (parent is None or parent.version_number + 1 != item.version_number))
        ):
            issues.append(VerificationIssue("PARENT_INVALID", "版本父提交不存在或版本号不连续。", item.commit_id, None, None))
        if item.commit_id not in reached:
            issues.append(VerificationIssue("COMMIT_UNREACHABLE", "版本不在 HEAD 的父链上。", item.commit_id, None, None))
        if counts[item.commit_id] != item.file_count:
            issues.append(VerificationIssue("SNAPSHOT_COUNT_MISMATCH", "快照文件数量与版本记录不一致。", item.commit_id, None, None))

    chunks = ChunkCancellation(task)
    task.report_progress(TaskProgress("校验历史对象", 0, len(objects), "files"))
    for index, (digest, (commit_id, path, size)) in enumerate(sorted(objects.items()), 1):
        check_cancelled(task)
        try:
            with store.open_verified(repo_id, digest, chunks, size_bytes=size):
                pass
        except VersionControlError as exc:
            if exc.code == "REPOSITORY_CORRUPT":
                if isinstance(exc.__cause__, FileNotFoundError):
                    code, message = "OBJECT_MISSING", "找不到快照所引用的对象文件。"
                else:
                    code, message = "OBJECT_MISMATCH", "对象文件的大小或 SHA-256 与记录不符。"
            elif exc.code in ("INVALID_ARGUMENT", "UNSAFE_PATH"):
                code, message = "OBJECT_INVALID", "对象摘要或存储路径不合法。"
            else:
                raise
            issues.append(VerificationIssue(code, message, commit_id, path, digest))
        task.report_progress(TaskProgress("校验历史对象", index, len(objects), "files"))
    check_cancelled(task)
    return VerifyReport(repo_id, tuple(issues))
