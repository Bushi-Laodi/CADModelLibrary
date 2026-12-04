# P6 前端详细设计

第二轮评审稿。以用户确认的 [HTML 原型](p6-ui-mockup.html) 为 P6 的视觉与交互基准，以 [P6 v1 冻结接口](P6-INTERFACES.md) 为业务基准。P6 有自己的导航、布局和状态。主窗口作为可以重新布置的应用外壳，为模型库与工程版本管理提供独立入口。P5 模型库的现有业务入口保留并纳入回归。

## 页面布局与组件

```text
主窗口导航     模型库 ｜ 工程版本管理
  工程列表      新建工程 ｜ 文件夹样式项目条目
  工程版本页    返回 ｜ 工程名 ｜ 当前版本 ｜ 绑定目录与状态
               扫描变化 ｜ 文件类型 ｜ 重新绑定 ｜ 比较版本 ｜ 完整性检查
               左侧提交树                         右侧 CAD 预览
               V3 删除旧零件                      Parts/s.step · 来源 V2
                 删除 → Parts → s.step           3D 模型与加载反馈
               V2 修改零件
               V1 初始化工程
```

| 组件 | 设计 |
| --- | --- |
| `ui/version_control/project_list.py` | 通过 `list_projects` 加载工程，采用文件夹样式条目，显示名称、最近提交时间和目录离线状态。点击后按 `repo_id` 导航。初次加载、空列表和加载失败分别展示。成功注册后进入新工程。 |
| `ui/version_control/project_page.py` | 呈现绑定目录、当前版本和工具栏。使用可调整宽度的左右分栏。操作和状态交给协调层。返回列表时保留列表位置，切换工程时清空文件选中状态。 |
| `ui/version_control/history_tree.py` | 提交按版本倒序排列，备注作主标题，版本号、时间和变更计数紧随其后。展开后按新增、修改、删除分组，再按目录层级建立文件节点。提供完整快照、整版导出入口。空提交显示无变更，失败时只在对应节点提供重试。 |
| `ui/version_control/preview_panel.py` | 提供 P6 独立的三维画布、版本标签、加载和失败状态。通过预览协调器请求模型，支持旋转、缩放和重置视角。 |
| `ui/version_control/dialogs/` | 承载新建、类型配置、扫描确认、提交、重新绑定预览、版本比较、快照浏览、导出和完整性报告。只负责输入及结果呈现。 |

## 分层与 P5 能力复用

| 层 | 职责与依赖 |
| --- | --- |
| P6 UI 层 | 全新实现工程列表、版本页、提交树、预览面板和弹窗。只向协调层发意图并订阅页面状态。P6 的页面设计不继承 P5 主窗口布局。 |
| 前端协调层 | 在 `ui/version_control/controller.py` 管理工程、扫描令牌、错误和长任务；在 `preview_controller.py` 管理请求序号、解析任务和 `preview_id`。依赖冻结接口、后台执行器和 CAD 预览适配器。 |
| 公共接口层 | `VersionControlPort`、DTO、错误和任务上下文是前后端唯一业务接缝。模拟服务与真实服务遵循同一接口与错误语义。 |
| CAD 能力层 | 复用 `core/cad/loader.py` 的 `load_polydata`、STEP/STL 加载与 OCP 转换，复用 `core/rendering/scene.py` 的 `ModelScene`。用独立 CAD 适配器封装任务投递、解析结果和结束通知。QVTK 画布与场景更新由 GUI 线程负责。 |

当前组件链为 `P5 MainWindow → ModelPreviewWidget → _PreviewLoadTask → CadLoader`。`ModelPreviewWidget` 同时组织 VTK 画布、解析线程池、请求过滤和关闭状态。`_PreviewLoadTask.run()` 已在 `finally` 内移除活动任务；成功、失败回调在 widget 内过滤过期请求，而且取消分支可直接返回。

调整后为 `P6 PreviewPanel → PreviewController → CAD 预览适配器 → 解析任务与 CadLoader`。准备和释放经 `VersionControlPort` 调用，模型呈现经适配器和 `ModelScene` 完成。提取现有解析任务的公共执行部分和每任务结束通知，P5 widget 可继续走原 `load_model`、`clear` 和显示信号。P6 使用自己的呈现层。UI 不访问 SQLite、对象仓库或线程的私有状态。真实服务和全局关闭由 `app.py` 的集成负责人接入。

| 现有文件 | 改动边界 |
| --- | --- |
| `ui/widgets/model_preview.py` | 提取解析执行和任务结束通知，保留 P5 的加载、清空和关闭语义。B 负责。 |
| `ui/main_window.py` | 接入独立导航、P6 页面与异步关闭汇总；可调整应用外壳。B 负责 UI 变更。 |
| `app.py` | 组装 P6 服务、数据根及退出顺序，适配 P6 被另一实例占用或初始化失败时的状态。共享负责人负责。 |
| `core/cad/loader.py`、`core/rendering/scene.py` | 以已验证的公共调用直接复用，任务拆分不要求修改底层几何算法。 |

## 操作与界面反馈

| 入口 | 调用与反馈 |
| --- | --- |
| 新建工程 | `list_file_types` 展示 STEP 与 STL 的默认选择。用户填写工程名、选择已有根目录，再调用 `register_project`。成功后显示 V1，空工程的 V1 展开显示无文件。重复绑定时保留输入并提示选其他目录。 |
| 进入工程 | `get_project` 与 `get_history` 独立取数。目录离线时显示提示，历史仍可加载。允许重新绑定，扫描和提交提示先恢复访问。进入、返回及窗口重新激活时按需刷新状态。 |
| 展开提交 | 首次展开调用 `get_commit_detail`，成功结果按 `(repo_id, commit_id)` 缓存。点击折叠只改变显示。等待响应时展示占位，失败后允许重试。 |
| 扫描和提交 | `scan_changes` 成功后展示分组清单和次数。`TRACKING_DISABLED` 标注停止跟踪。无变化时禁用提交，失败时清空旧令牌。用户填写备注后调用 `commit`。`STALE_PREVIEW` 时保留输入的备注，要求重扫并重新确认。成功后刷新 HEAD 与历史。 |
| 类型配置 | 读取预设与当前选择，至少保留一种。调用 `update_file_types` 保存后使旧扫描结果失效，告知用户下次提交才形成新的历史快照。 |
| 重新绑定 | 选择候选目录，`preview_rebind` 返回差异。用户确认后传令牌给 `confirm_rebind`。成功刷新路径和可用状态，保留提交序号。 |
| 比较版本 | 选择同一仓库内两个不同版本，按基准到目标的方向调用 `compare_versions`。按新增、修改、删除分组展示结果，支持交换顺序。单一版本时提示需要另一次提交。 |
| 查看文件历史 | 从文件节点按同一相对路径查看变化。后台使用 `get_history` 及 `get_commit_detail` 分批读取并从已加载详情中筛选，显示新增、修改或删除的版本。用户可从结果中选择版本预览。重命名仍以原路径删除、新路径新增呈现，不推断跨路径身份。 |
| 浏览完整快照 | 调用 `get_snapshot_files` 显示这次提交的完整目录树。支持选择历史文件提取，双击目录展开或收起，点击 CAD 文件进入预览。空快照仍可整版导出。 |
| 导出 | 选择已有保存位置并填写新目录名。整版调用 `export_version`，勾选文件调用 `export_files`。展示进度和可取消状态，收到 `ExportResult` 后才显示成功。遇到冲突保留原选择，允许改名或另选位置。 |
| 完整性检查 | `verify_repository` 返回问题列表。空列表显示通过，问题列表展示文件路径或提交 ID。任务自身失败时显示操作错误。 |

## 历史模型预览

点击普通文件节点立即更新来源标签并显示加载状态。新增、修改及完整快照使用所选提交，删除节点使用父提交。目录节点只负责展开。用实际来源提交的版本号作标签，避免把被删除的模型标成当前提交的内容。

协调器用递增 `request_seq` 判断显示是否过期，用唯一 `task_id` 标识每次实际提交给解析适配器的任务，维护 `task_id → preview_id`。适配器接受任务前的失败由协调器立即释放，接受后由适配器从读取任务的 `finally` 发出一次独立的 `read_finished(task_id)`，包括取消前未读取、正常完成和读取失败。该信号不做请求序号过滤。准备取消且没有返回资源时由后端收尾；只要返回了资源就由协调器跟踪到释放成功。失败释放记录诊断并有界重试，仍失败则由会话收尾和下次启动恢复处理。

### 正常读取与释放

```mermaid
sequenceDiagram
    participant U as P6 界面
    participant C as 预览协调器
    participant S as VersionControlPort
    participant W as CAD 解析适配器
    U->>C: 选择历史文件
    C->>S: prepare_preview
    S-->>C: PreviewSource
    C->>W: task_id 与临时路径
    W-->>C: 模型或解析错误
    C-->>U: 当前请求才更新界面
    W-->>C: read_finished(task_id)
    C->>S: 后台 release_preview(preview_id)
```

### 取消与过期

```mermaid
sequenceDiagram
    participant U as P6 界面
    participant C as 预览协调器
    participant S as 版本服务
    participant W as CAD 解析适配器
    U->>C: 取消、切换文件或工程
    C->>C: 旧请求失效，设置取消标记
    alt 准备中且未产生临时资源
        S-->>C: CANCELLED 或失败
    else 已返回资源且尚未交给解析器
        C->>S: 直接排队释放
    else 解析器已接受任务
        W-->>C: 旧显示结果被忽略
        W-->>C: read_finished(task_id)
        C->>S: 实际读取结束后释放
    end
```

### 应用退出

```mermaid
sequenceDiagram
    participant A as 主窗口
    participant C as P6 协调器
    participant W as 准备与解析任务
    participant S as 版本服务
    A->>C: 开始关闭
    C->>C: 停止接收工作，取消可取消请求
    C->>W: 等待准备、解析及正在发布的工作
    W-->>C: 完成事件与最后一批资源
    C->>S: 等待释放队列与会话收尾
    S-->>C: 收尾完成或记录可恢复残留
    C-->>A: P6 已排空
    A->>A: 其余组件也排空后退出 GUI
```

## 后台任务、并发和关闭

- 使用现有 `QThreadPool`、`QRunnable` 和排队信号的模式。主窗口现有任务提交函数为私有实现，P6 复用其生命周期思路。通用执行器的提取及接入作为前端与共享文件负责人协调的实现点。扫描、数据库调用、目录状态查询和临时文件清理在工作线程执行。Qt/VTK 界面对象由 GUI 线程管理。
- 界面使用加载中、成功、失败、取消和结果过期等状态。同一工程的写动作在运行期间禁用重复点击。历史读取可以独立操作，服务仍防止并发写。对话框使用阶段文字及总量可知的进度条。总量未知时显示不定进度。
- v1 的 `TaskProgress.phase` 用于显示。界面点击取消后显示「正在请求取消」，直到服务返回 `CANCELLED` 或真实操作结果。进入最终发布后，成功结果仍需显示为成功。
- 主窗口关闭时停止提交新任务，向可取消任务发出取消请求，并等待 P6 任务、预览解析及释放操作排空，再结束应用。旧模型库、缩略图和 P6 的关闭信号一起纳入现有收尾流程。

## 前端交付顺序

先用模拟服务完成工程列表、维护弹窗和提交树。再完成历史快照、版本比较、导出及完整性报告，接入 CAD 预览、并发切换与释放逻辑。最终在真实服务下验证联调场景。验收条件见 [P6 验收方案](P6-TEST-PLAN.md)。
