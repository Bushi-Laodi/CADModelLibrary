# P6 工程版本管理公共接口 v1

状态：已冻结。本文是 P6 v1 前后端开发与联调的公共契约基线。后续公共接口变更须说明原因、影响与迁移方案，并经总控确认。

## 1. 接入边界

`app.py` 将独立的 `VersionControlPort` 实现注入「工程版本管理」页面。前端可用同一协议的模拟服务开发。现有 `ModelServicePort` 保持原签名，工程文件按字节管理，扫描和提交无需调用模型导入或 CAD 解析。数据库表、对象文件路径和崩溃恢复日志由后端管理。

首版支持单仓库绑定单一工程根目录、线性提交历史、文件级比较和历史导出。工作区只读访问，版本数据保存在应用的数据根目录内。历史操作直接读取指定提交，即使原工程目录不可访问，也可浏览、比较和导出已有历史。

## 2. 公共操作

服务是同步 Python 接口，由前端任务执行器将耗时方法放到工作线程。表中 `task` 表示仅包含进度回调和取消检查的 `TaskContext`。

```python
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol


class VersionControlPort(Protocol):
    def list_projects(self) -> list[ProjectRecord]: ...
    def get_project(self, repo_id: str) -> ProjectRecord: ...
    def list_file_types(self) -> tuple[FileType, ...]: ...
    def register_project(
        self, name: str, root_path: Path, file_type_ids: Sequence[str], task: TaskContext,
    ) -> CommitRecord: ...
    def update_file_types(self, repo_id: str, file_type_ids: Sequence[str]) -> ProjectRecord: ...
    def scan_changes(self, repo_id: str, task: TaskContext) -> ChangePreview: ...
    def commit(
        self, repo_id: str, preview_token: str, message: str, task: TaskContext,
    ) -> CommitRecord: ...
    def preview_rebind(self, repo_id: str, new_root_path: Path, task: TaskContext) -> ChangePreview: ...
    def confirm_rebind(self, repo_id: str, preview_token: str, task: TaskContext) -> ProjectRecord: ...
    def get_history(self, repo_id: str) -> list[CommitRecord]: ...
    def get_commit_detail(self, repo_id: str, commit_id: str) -> CommitDetail: ...
    def get_snapshot_files(self, repo_id: str, commit_id: str) -> tuple[SnapshotFile, ...]: ...
    def prepare_preview(
        self, repo_id: str, commit_id: str, relative_path: str, task: TaskContext,
    ) -> PreviewSource: ...
    def release_preview(self, preview_id: str) -> None: ...
    def compare_versions(
        self, repo_id: str, base_commit_id: str, target_commit_id: str, task: TaskContext,
    ) -> tuple[FileChange, ...]: ...
    def export_version(self, repo_id: str, commit_id: str, target_dir: Path, task: TaskContext) -> ExportResult: ...
    def export_files(
        self, repo_id: str, commit_id: str, relative_paths: Sequence[str], target_dir: Path, task: TaskContext,
    ) -> ExportResult: ...
    def verify_repository(self, repo_id: str, task: TaskContext) -> VerifyReport: ...
```

| 方法 | 返回值与语义 |
| --- | --- |
| `list_projects() -> list[ProjectRecord]` | 列出工程仓库，包括工作区不可用的仓库。 |
| `get_project(repo_id) -> ProjectRecord` | 获取绑定路径、工作区状态、版本和文件类型配置。 |
| `list_file_types() -> tuple[FileType, ...]` | 返回两个预设项，`step` 对应 `.step`、`.stp`，`stl` 对应 `.stl`，两者默认启用。扩展名大小写不敏感，v1 跟踪与预览使用同一格式范围。 |
| `register_project(name, root_path, file_type_ids, task) -> CommitRecord` | 校验目录并创建仓库和初始提交。整个操作成功后，仓库才可查询。 |
| `update_file_types(repo_id, file_type_ids) -> ProjectRecord` | 保存预设类型配置，使旧扫描结果失效。已有历史继续可读。 |
| `scan_changes(repo_id, task) -> ChangePreview` | 将当前目录与最新提交比较。只有完整扫描才返回可提交的预览。 |
| `commit(repo_id, preview_token, message, task) -> CommitRecord` | 根据用户确认的预览提交整个受管工程，提交说明去掉首尾空白后须非空。 |
| `preview_rebind(repo_id, new_root_path, task) -> ChangePreview` | 扫描候选目录，按当前配置与最新提交比较。 |
| `confirm_rebind(repo_id, preview_token, task) -> ProjectRecord` | 重新校验确认依据后更新绑定路径。该操作无新提交。 |
| `get_history(repo_id) -> list[CommitRecord]` | 按版本序号降序返回已完成提交的备注、时间和变化汇总，供历史列表使用。 |
| `get_commit_detail(repo_id, commit_id) -> CommitDetail` | 返回本次提交相对父提交的新增、修改和删除明细，供展开提交时使用。 |
| `get_snapshot_files(repo_id, commit_id) -> tuple[SnapshotFile, ...]` | 返回该版本的全部受管文件，供浏览完整快照和选择要导出的文件。 |
| `prepare_preview(repo_id, commit_id, relative_path, task) -> PreviewSource` | 从指定历史快照准备一份保留 CAD 扩展名的受管预览临时文件。 |
| `release_preview(preview_id: str) -> None` | 释放预览临时文件。允许对同一标识重复调用；标识由应用签发，调用方不传文件路径。 |
| `compare_versions(repo_id, base_commit_id, target_commit_id, task) -> tuple[FileChange, ...]` | 按用户选定的基准版本到目标版本的方向比较同一仓库的两个不同提交。仅返回新增、修改和删除，支持反向比较。 |
| `export_version(repo_id, commit_id, target_dir, task) -> ExportResult` | 导出指定提交的全部受管文件。 |
| `export_files(repo_id, commit_id, relative_paths, target_dir, task) -> ExportResult` | 导出非空的一组指定文件，保留工程相对路径。 |
| `verify_repository(repo_id, task) -> VerifyReport` | 检查提交关系、快照引用、对象存在性及内容哈希，返回发现的问题。 |

`file_type_ids` 至少包含一个有效预设 ID，重复或未知 ID 返回 `INVALID_ARGUMENT`。`relative_paths` 至少包含一个互异且安全的快照路径。序列入参使用列表或元组。工程根路径、候选根路径和最终导出目录使用 `pathlib.Path`。快照路径使用相对于工程根目录的 POSIX 字符串。时间使用 UTC ISO 8601 字符串。对提交的任何操作都校验该提交属于调用指定的仓库。

## 3. 数据契约

数据记录使用不可变 dataclass。状态、原因及进度单位按表中的字符串值传递。

| 类型 | 字段 |
| --- | --- |
| `FileType` | `id: str`、`label: str`、`extensions: tuple[str, ...]`、`enabled_by_default: bool`。 |
| `ProjectRecord` | `repo_id: str`、`name: str`、`root_path: Path`、`workspace_status: WorkspaceStatus`、`file_type_ids: tuple[str, ...]`、`head_commit_id: str`、`version_number: int`、`file_count: int`、`created_at: str`、`last_commit_at: str`。`WorkspaceStatus` 为 `AVAILABLE` 或 `UNAVAILABLE`，仅表示查询时能否访问绑定根目录。 |
| `CommitRecord` | `repo_id: str`、`commit_id: str`、`parent_commit_id: str \| None`、`version_number: int`、`message: str`、`created_at: str`、`file_count: int`、`changes: ChangeSummary`。首个版本序号为 1，父提交为空。 |
| `CommitDetail` | `commit: CommitRecord`、`file_changes: tuple[FileChange, ...]`。只含 `ADDED`、`MODIFIED`、`DELETED`，各类条数与 `commit.changes` 对应。初始提交以空快照为比较基准，所有受管文件标为 `ADDED`。 |
| `SnapshotFile` | `relative_path: str`、`sha256: str`、`size_bytes: int`。 |
| `PreviewSource` | `preview_id: str`、`repo_id: str`、`commit_id: str`、`relative_path: str`、`local_path: Path`。`commit_id` 指实际提供文件内容的提交。`local_path` 由应用生成，仅供 CAD 预览加载。 |
| `ChangeSummary` | `added: int`、`modified: int`、`deleted: int`、`unchanged: int`。 |
| `FileChange` | `relative_path: str`、`status: ChangeStatus`、`before: SnapshotFile \| None`、`after: SnapshotFile \| None`、`removal_reason: RemovalReason \| None`。`ChangeStatus` 为 `ADDED`、`MODIFIED`、`DELETED` 或 `UNCHANGED`。`RemovalReason` 为 `MISSING_FROM_WORKSPACE` 或 `TRACKING_DISABLED`。普通历史快照比较、非删除项使用 `None`。 |
| `ChangePreview` | `repo_id: str`、`base_commit_id: str`、`root_path: Path`、`kind: Literal['commit', 'rebind']`、`token: str`、`summary: ChangeSummary`、`files: tuple[FileChange, ...]`。 |
| `ExportResult` | `target_dir: Path`、`file_count: int`、`bytes_written: int`。发布完成且文件哈希校验通过后返回。 |
| `VerifyReport` | `repo_id: str`、`issues: tuple[VerificationIssue, ...]`。完整性检查成功执行时，空问题列表表示通过。 |
| `VerificationIssue` | `code: str`、`message: str`、`commit_id: str \| None`、`relative_path: str \| None`、`object_hash: str \| None`。 |
| `TaskContext` | 提供 `is_cancelled() -> bool` 和 `report_progress(progress: TaskProgress) -> None`。操作者可观察进度及请求取消，回调可在工作线程调用。 |
| `TaskProgress` | `phase: str`、`completed: int`、`total: int \| None`、`unit: Literal['files', 'bytes']`。`phase` 用于显示当前阶段，阶段内独立计数，总量未知时为 `None`。 |

## 4. 确认、取消与错误

- **注册与提交。** 注册时自动生成 V1，初始备注为「初始化工程」。目录可访问且扫描完整时，允许没有受管文件的空快照。后续只做整工程提交。没有新增、修改或删除时，前端禁用提交按钮，后端拒绝创建提交并返回 `NO_CHANGES`。扫描不完整时禁止提交。重命名和移动按旧路径删除、新路径新增展示，相同内容仍可复用对象。
- **目录绑定冲突。** 同一实际工程根目录只能绑定一个仓库。后端在注册和确认重新绑定时检查解析后的目录，冲突返回 `ROOT_ALREADY_BOUND`。重新绑定到当前根目录返回 `INVALID_ARGUMENT`。
- **预览有效性。** `token` 由服务签发，绑定仓库、操作类型、根目录、基准提交、文件类型配置和确认过的扫描结果。提交或确认重新绑定时，服务重新验证这些条件。内容、路径、最新提交或配置已变更，或者应用重启使令牌失效时，返回 `STALE_PREVIEW` 并要求重新扫描。
- **文件类型变更。** 停用某种类型后，下一次扫描或重新绑定预览将旧快照里的相应文件显示为 `DELETED`，原因为 `TRACKING_DISABLED`。受管路径在完整扫描中缺失时，原因为 `MISSING_FROM_WORKSPACE`。界面对前者标注「停止跟踪」，对后者标注「工作区路径缺失」。提交时保存删除原因供提交详情读取。停用配置不会删除工程目录中的文件，也不会改变历史快照。
- **历史导出。** 整版和选取文件导出均由用户选择已有的上级目录及新目录名称，前端将完整新目录路径作为 `target_dir` 传给服务。导出时由服务创建新目录。目标已存在时返回 `EXPORT_CONFLICT`，界面允许改名或选择其他位置。服务先在目标同卷的临时区域写入并验证所有文件，再以拒绝覆盖的方式发布。发布时若发现目标已被创建，同样返回冲突。路径穿越和会将写入引向绑定工程目录或应用存储的目标须被拒绝。
- **后台进度。** 进度由前端执行器转送到 GUI 线程。服务只调用 `TaskContext`，无需接收 Qt 对象。
- **取消边界。** 任务在扫描、分块读写和校验过程中协作响应取消。发布开始前确认取消，返回 `CANCELLED` 并清理本次临时数据。进入最终发布阶段后，以实际发布结果报告成功或失败。窗口退出时先停止接收新任务，再等待正在发布或清理的任务结束。

服务错误继承 `CadLibraryError`，提供字符串属性 `code` 与 `message`。前端按错误码处理，`message` 用于展示。

| 错误码 | 前端处理 |
| --- | --- |
| `INVALID_ARGUMENT`、`PROJECT_NOT_FOUND`、`COMMIT_NOT_FOUND` | 提示修正输入或刷新页面。 |
| `ROOT_UNAVAILABLE`、`SCAN_INCOMPLETE` | 提示检查路径或文件访问权限，保留历史入口，禁用基于本次结果的提交。 |
| `ROOT_ALREADY_BOUND` | 提示该目录已绑定其他工程，可返回工程列表查看或重新选择目录。 |
| `STALE_PREVIEW`、`NO_CHANGES` | 前者要求重新扫描确认，后者提示没有可提交的变化。 |
| `REPOSITORY_BUSY` | 提示仓库已有写操作，等待完成后可重试。 |
| `SNAPSHOT_FILE_NOT_FOUND`、`EXPORT_CONFLICT`、`UNSAFE_PATH` | 提示重新选择历史文件或导出目录。 |
| `PREVIEW_UNSUPPORTED` | 文件依然可以从历史版本导出，当前 CAD 预览器无法展示该格式。 |
| `REPOSITORY_CORRUPT`、`STORAGE_ERROR`、`REPOSITORY_ERROR` | 提示数据不可用或操作失败。校验未通过时不显示导出成功。 |
| `CANCELLED` | 显示任务已取消。 |

## 5. 工程浏览与提交树

- **工程列表。** 采用类似 Windows 文件资源管理器的浏览方式。每个工程是一个文件夹样式的条目，显示工程名称和最近提交时间。列表由 `list_projects()` 提供，点击条目按 `repo_id` 进入该工程的版本管理页。版本页保留返回工程列表的入口。
- **工作区离线。** 工程列表和版本页显示「工程目录不可用」。扫描和提交入口提示恢复访问或重新绑定，并保留历史查询、预览、比较、导出和重新绑定入口。列表与详情的目录检查放到后台。扫描、提交仍须自行校验目录是否可用，避免依赖过期的页面状态。
- **版本历史。** 进入工程后调用 `get_history()`。从上到下排列最新提交到初始提交，每个提交是一条可独立展开的树节点。提交备注作为主标题，附带版本号、提交时间以及新增、修改、删除数量。
- **展开提交。** 首次展开节点时，按 `repo_id` 和 `commit_id` 在后台调用 `get_commit_detail()`。子树首先按「新增」「修改」「删除」分组，再按工程相对路径拆成目录与文件节点。无变更的分组可省略。初始空提交展开时显示「本次提交没有文件变更」。
- **加载与切换。** 展开时显示加载状态，失败时在该节点提供重试。切换工程后丢弃旧页面的异步结果。提交成功后刷新对应工程的历史，把新提交显示在顶部。
- **完整快照。** 从提交节点进入完整版本文件视图时调用 `get_snapshot_files()`。展开后的变更树和完整快照均由已提交的数据生成，当前绑定目录离线时仍可浏览。

## 6. 原型到正式界面的接线

以 [P6 HTML 原型](p6-ui-mockup.html) 为交互基准，由前端负责导航、弹窗和树节点展开，后端返回数据和操作结果。

| 界面操作 | 调用顺序与页面反馈 |
| --- | --- |
| 新建工程 | `list_file_types` 读取预设，用户通过目录选择器指定根目录，`register_project` 成功后进入创建的工程，显示初始提交。 |
| 修改文件类型 | `list_file_types` 提供可选项，`get_project` 提供已选配置，`update_file_types` 保存。若页面有旧扫描结果，清除后允许重新扫描。 |
| 扫描并提交 | `scan_changes` 返回变化和确认令牌。用户填写备注后将令牌交给 `commit`，成功后刷新历史。令牌失效时回到扫描步骤。 |
| 重新绑定 | 先用 `preview_rebind` 展示候选目录及差异，再用令牌调用 `confirm_rebind`。成功后刷新绑定路径，提交历史仍按原版本显示。 |
| 比较版本 | 从当前仓库的历史中选择基准和目标，调用 `compare_versions`，按方向展示变化。反向比较时，新增和删除互换。 |
| 预览历史 CAD 文件 | 点击提交的变更树或完整快照中的文件，后台调用 `prepare_preview`，再在右侧复用现有 `ModelPreviewWidget` 显示该版本的模型。被删除的文件使用父提交中的内容，标明来源版本。 |
| 整版导出或历史文件提取 | 整版调用 `export_version`。文件提取先由 `get_snapshot_files` 提供可选路径，再调用 `export_files`。仅在服务返回成功后显示交付路径。 |
| 完整性检查 | 调用 `verify_repository`。检查完成且问题列表为空时显示通过；发现问题时展示报告；检查任务执行失败时展示操作错误。 |

原型里的「模拟工作区修改」、示例目录内容、导出冲突注入和检查结果选择用于演示。正式版分别通过真实工程目录、目标路径和仓库数据得到状态。对象去重在提交过程中完成，前端只展示已确认的文件变化和实际任务进度。

## 7. 文件版本与历史预览规则

- **跟踪变化。** 文件身份取工程相对路径，内容身份取 SHA-256。相对路径首次出现为新增。同一路径的哈希改变为修改。路径消失为删除。时间变化但内容相同仍为未修改。路径移动按删除和新增显示，相同字节复用同一个对象。
- **保存提交。** 比较在完整扫描结果上进行。确认后校验工作区是否仍与预览相符，边读边将要保存的内容写入暂存并计算哈希，保证快照引用的是实际保存的字节。发现文件在过程中被改写、移动、无法读取或扫描结果失效时，中止提交并提示重扫。每次发布完整快照，新增、修改使用匹配的对象，未变化文件沿用旧对象，删除只移出新快照。
- **历史对象保留。** 每个对象保存文件的完整原始字节。任何已发布快照仍引用的对象都必须保留，后续提交、停止跟踪和仓库清理不得移除它。版本仓库的对象与快照由应用管理，普通界面仅展示工程、提交和历史文件。
- **导出指定版本。** 由提交 ID 读取完整快照，逐项按相对路径还原文件和校验 SHA-256。先写目标同卷的临时区，全部通过后发布到新目录。单文件或多文件提取复用相同逻辑，只处理用户选中的路径。导出期间不读取当前工程目录。
- **点击预览。** 首版复用 `.step`、`.stp`、`.stl` 解析能力。新增、修改与完整快照中的文件默认预览当前选中提交；删除项显示父提交的最后一份内容。预览面板显示文件路径和来源版本。文件格式不支持、内容损坏或解析失败时，在面板显示错误，历史树仍可用。
- **预览生命周期。** 服务校验提交归属和快照路径，从对象存储生成保留原扩展名的临时副本。预览准备与 CAD 解析在后台执行，GUI 线程更新预览。准备失败或取消且未返回 `PreviewSource` 时，由服务清理本次临时数据。若准备完成但请求已过期且未交给解析器，前端立即调用 `release_preview`。已交给解析器的文件，必须等读取任务实际结束后再释放，涵盖成功、失败、取消和被替换。快速切换文件或工程时，仅接受当前请求的显示结果。窗口退出时先等准备及解析任务排空，再清理会话遗留文件。

## 8. 联调验收

1. 注册空工程应得到空的 V1。扫描无变化时提交按钮不可用，直接调用提交也应返回 `NO_CHANGES`。验证 `.step`、`.stp`、`.stl` 均可跟踪和预览，额外扩展名不在 v1 预设中。
2. 用「注册 → 修改 → 扫描确认 → 提交 → 导出旧版本」评审正常交互，用「扫描后文件变化」「导出冲突」「退出时遇到提交发布」评审错误与任务收尾。
3. 用 V1 `{Assembly/A.step, Parts/A.step}`、V2 `新增 B.stl、修改 Parts/A.step`、V3 `删除 B.stl` 验收历史树。展开 V2 应显示新增和修改，浏览 V2 完整快照应同时看到两个目录下的 `A.step`。切换工程时，旧请求的返回结果不得覆盖新页面。
4. 验收重新绑定后提交序列不变。再把当前工程目录移走，确认 V2 仍可浏览、比较、整版导出和单文件提取。逐文件比较历史导出路径和 SHA-256。导出到已有目录时应保留目标原有文件。
5. 在提交和导出发布前取消，检查没有新增成功提交或交付目录。对历史对象缺失的仓库，完整性检查应返回问题，受影响的版本导出应失败。
6. 验收同一路径在 V1 和 V2 分别预览各自内容，删除项预览父版本。移动原工程目录后重复预览，并检查快速切换文件时不会显示上一次请求的模型。
7. 在 V1 提交 `s.step`，V2 删除后提交，再移走原工程目录。V1 导出必须包含原相对路径和字节一致的 `s.step`，V2 导出不包含该文件。列表及版本页应标明目录不可用，历史操作仍可访问。另用停用 STL 类型的场景验证提交详情能区分停止跟踪与路径缺失。
8. 验收准备失败、快速切换、解析失败和关闭窗口时的预览清理。检查文件在解析线程结束前仍可读取，结束后可释放，重复释放安全。
9. 公共契约的 Python 定义由总控指定的单一负责人落地。前端用模拟服务开发，后端按同一契约实现真实服务，联调时由 `app.py` 注入真实实现。
