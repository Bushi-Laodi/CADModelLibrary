from collections.abc import Sequence
from dataclasses import MISSING, FrozenInstanceError, fields
from inspect import Parameter, signature
from pathlib import Path
from typing import Literal, Protocol, get_type_hints

import pytest

from cad_library.contracts import (
    ChangePreview,
    ChangeStatus,
    ChangeSummary,
    CommitDetail,
    CommitRecord,
    ExportResult,
    FileChange,
    FileType,
    PreviewSource,
    ProjectRecord,
    RemovalReason,
    SnapshotFile,
    TaskContext,
    TaskProgress,
    VerificationIssue,
    VerifyReport,
    VersionControlPort,
    WorkspaceStatus,
)
from cad_library.exceptions import CadLibraryError, VersionControlError


DTO_FIELDS = {
    FileType: dict(id=str, label=str, extensions=tuple[str, ...], enabled_by_default=bool),
    ProjectRecord: dict(
        repo_id=str, name=str, root_path=Path, workspace_status=WorkspaceStatus,
        file_type_ids=tuple[str, ...], head_commit_id=str, version_number=int,
        file_count=int, created_at=str, last_commit_at=str,
    ),
    CommitRecord: dict(
        repo_id=str, commit_id=str, parent_commit_id=str | None, version_number=int,
        message=str, created_at=str, file_count=int, changes=ChangeSummary,
    ),
    CommitDetail: dict(commit=CommitRecord, file_changes=tuple[FileChange, ...]),
    SnapshotFile: dict(relative_path=str, sha256=str, size_bytes=int),
    PreviewSource: dict(preview_id=str, repo_id=str, commit_id=str, relative_path=str, local_path=Path),
    ChangeSummary: dict(added=int, modified=int, deleted=int, unchanged=int),
    FileChange: dict(
        relative_path=str, status=ChangeStatus, before=SnapshotFile | None,
        after=SnapshotFile | None, removal_reason=RemovalReason | None,
    ),
    ChangePreview: dict(
        repo_id=str, base_commit_id=str, root_path=Path, kind=Literal["commit", "rebind"],
        token=str, summary=ChangeSummary, files=tuple[FileChange, ...],
    ),
    ExportResult: dict(target_dir=Path, file_count=int, bytes_written=int),
    VerifyReport: dict(repo_id=str, issues=tuple[VerificationIssue, ...]),
    VerificationIssue: dict(
        code=str, message=str, commit_id=str | None, relative_path=str | None, object_hash=str | None,
    ),
    TaskProgress: dict(phase=str, completed=int, total=int | None, unit=Literal["files", "bytes"]),
}


@pytest.mark.parametrize("dto", DTO_FIELDS, ids=lambda dto: dto.__name__)
def test_dto_fields_and_immutability(dto: type) -> None:
    declared_fields = fields(dto)
    assert tuple(field.name for field in declared_fields) == tuple(DTO_FIELDS[dto])
    assert get_type_hints(dto) == DTO_FIELDS[dto]
    assert dto.__dataclass_params__.frozen
    for field in declared_fields:
        assert field.default is MISSING
        assert field.default_factory is MISSING

    # Bypass initialization to exercise the generated assignment guard in isolation.
    instance = object.__new__(dto)
    with pytest.raises(FrozenInstanceError):
        setattr(instance, declared_fields[0].name, None)


def test_p6_status_literals() -> None:
    assert WorkspaceStatus == Literal["AVAILABLE", "UNAVAILABLE"]
    assert ChangeStatus == Literal["ADDED", "MODIFIED", "DELETED", "UNCHANGED"]
    assert RemovalReason == Literal["MISSING_FROM_WORKSPACE", "TRACKING_DISABLED"]


VERSION_CONTROL_SIGNATURES = {
    "list_projects": ({}, list[ProjectRecord]),
    "get_project": (dict(repo_id=str), ProjectRecord),
    "list_file_types": ({}, tuple[FileType, ...]),
    "register_project": (
        dict(name=str, root_path=Path, file_type_ids=Sequence[str], task=TaskContext), CommitRecord,
    ),
    "update_file_types": (dict(repo_id=str, file_type_ids=Sequence[str]), ProjectRecord),
    "scan_changes": (dict(repo_id=str, task=TaskContext), ChangePreview),
    "commit": (dict(repo_id=str, preview_token=str, message=str, task=TaskContext), CommitRecord),
    "preview_rebind": (dict(repo_id=str, new_root_path=Path, task=TaskContext), ChangePreview),
    "confirm_rebind": (dict(repo_id=str, preview_token=str, task=TaskContext), ProjectRecord),
    "get_history": (dict(repo_id=str), list[CommitRecord]),
    "get_commit_detail": (dict(repo_id=str, commit_id=str), CommitDetail),
    "get_snapshot_files": (dict(repo_id=str, commit_id=str), tuple[SnapshotFile, ...]),
    "prepare_preview": (
        dict(repo_id=str, commit_id=str, relative_path=str, task=TaskContext), PreviewSource,
    ),
    "release_preview": (dict(preview_id=str), type(None)),
    "compare_versions": (
        dict(repo_id=str, base_commit_id=str, target_commit_id=str, task=TaskContext),
        tuple[FileChange, ...],
    ),
    "export_version": (dict(repo_id=str, commit_id=str, target_dir=Path, task=TaskContext), ExportResult),
    "export_files": (
        dict(repo_id=str, commit_id=str, relative_paths=Sequence[str], target_dir=Path, task=TaskContext),
        ExportResult,
    ),
    "verify_repository": (dict(repo_id=str, task=TaskContext), VerifyReport),
}


@pytest.mark.parametrize(
    ("protocol", "expected"),
    [
        (VersionControlPort, VERSION_CONTROL_SIGNATURES),
        (TaskContext, {"is_cancelled": ({}, bool), "report_progress": (dict(progress=TaskProgress), type(None))}),
    ],
    ids=["version-control", "task-context"],
)
def test_protocol_signatures(protocol: type, expected: dict[str, tuple[dict, object]]) -> None:
    assert Protocol in protocol.__bases__
    assert {name for name in vars(protocol) if not name.startswith("_")} == expected.keys()
    for name, (parameters, return_type) in expected.items():
        method = getattr(protocol, name)
        method_signature = signature(method)
        assert tuple(method_signature.parameters) == ("self", *parameters), name
        for parameter in method_signature.parameters.values():
            assert parameter.kind is Parameter.POSITIONAL_OR_KEYWORD, name
            assert parameter.default is Parameter.empty, name
        assert get_type_hints(method) == {**parameters, "return": return_type}, name


@pytest.mark.parametrize(
    "code",
    [
        "INVALID_ARGUMENT", "PROJECT_NOT_FOUND", "COMMIT_NOT_FOUND",
        "ROOT_UNAVAILABLE", "SCAN_INCOMPLETE", "ROOT_ALREADY_BOUND",
        "STALE_PREVIEW", "NO_CHANGES", "REPOSITORY_BUSY",
        "SNAPSHOT_FILE_NOT_FOUND", "EXPORT_CONFLICT", "UNSAFE_PATH",
        "PREVIEW_UNSUPPORTED", "REPOSITORY_CORRUPT", "STORAGE_ERROR",
        "REPOSITORY_ERROR", "CANCELLED",
    ],
)
def test_version_control_error(code: str) -> None:
    message = "操作失败"
    with pytest.raises(CadLibraryError) as caught:
        raise VersionControlError(code=code, message=message)
    error = caught.value
    assert isinstance(error, VersionControlError)
    assert error.code == code
    assert error.message == message
    assert error.args == (message,)
    assert str(error) == message
