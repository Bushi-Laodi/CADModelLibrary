# P6 后端详细设计

第二轮评审稿。以 [P6 v1 冻结接口](P6-INTERFACES.md) 为准。独立 SQLite 管理完整快照，文件内容在各仓库内按 SHA-256 去重。Windows 路径、发布与恢复能力须通过实机验收。

## 模块与依赖

| 位置 | 职责 |
| --- | --- |
| `services/version_control_service.py` | 实现 `VersionControlPort`，协调操作、令牌、仓库写锁、取消与错误转换。 |
| `repositories/version_control/` | 独立数据库初始化与迁移、工程和提交查询、快照事务、发布操作日志。每个工作单元独立连接，启用外键，写入使用短事务。 |
| `core/storage/version_control/` | 路径校验、工作区扫描、SHA-256 分块读取、对象存储、导出与预览临时文件。纯差异计算与文件 IO 分离。 |
| `config.py` | 解析应用数据根，提供 P6 存储位置。测试注入临时数据根。 |
| `app.py` | 由共享文件负责人接入真实服务；首次写入前完成 P6 初始化与恢复。 |

P6 使用现有配置和日志约定，沿用后台独立连接与参数化 SQL 的做法。现有模型库 SQLite Schema 1 和 `ModelServicePort` 沿用原定义。工作区扫描按文件字节处理，CAD 解析交给前端预览流程。

## 数据根与数据模型

```text
<P6 数据根>/
  version_control.sqlite3
  repositories/<repo_id>/objects/<hash[:2]>/<sha256>
  staging/<operation_id>/
  previews/<session_id>/
  locks/instance.lock
```

组装根解析并注入一个**绝对的 P6 数据根**，优先级为显式注入、`CADMODELLIBRARY_P6_DATA_ROOT` 的绝对路径、运行模式默认值。正式版默认 `%LOCALAPPDATA%\CADModelLibrary\version_control`，环境值缺失或无效时报告配置错误。开发启动配置显式指定该 worktree 的 `data/version_control`，测试从 `tmp_path` 注入。相对覆盖、网络卷和不满足路径策略的根均拒绝，启动工作目录不参与解析。现有 P5 模型库的数据根仍由 `LibraryConfig.for_workspace` 管理。

软件升级沿用原 P6 数据根。若曾用开发根保存历史，需在退出后按本设计的备份与恢复流程显式迁移，首次启动不静默挪库。卸载默认保留数据，清除历史需另行明确授权。移动原 CAD 工程仅影响绑定路径，重新绑定后仍使用原仓库 ID。仓库 ID 仅由应用内部生成，不写入用户工程目录。

SQLite 保存工程绑定、提交和完整快照。每个工程拥有独立对象目录，路径由仓库 ID 和哈希推导。同仓库同内容只保存一份完整字节。`snapshot_files` 表达每次提交的完整快照，允许零行。

| 表 | 主键、字段与约束 |
| --- | --- |
| `projects` | `repo_id TEXT` 主键。保存 `name`、`root_path`、`root_key`、`head_commit_id`、`created_at`、`updated_at`、`config_revision`。`root_key` 唯一。HEAD 使用 `(repo_id, head_commit_id)` 外键，允许在注册事务内短暂为空。 |
| `project_file_types` | `(repo_id, type_id)` 主键。仓库外键。`type_id` 限定 `step`、`stl`。服务保证至少一项。 |
| `commits` | `(repo_id, commit_id)` 主键。保存 `parent_commit_id`、`version_number`、`message`、`created_at`、文件总数与四类变化计数。`(repo_id, version_number)` 唯一。父提交使用同仓库复合外键。 |
| `objects` | `(repo_id, sha256)` 主键。保存 `size_bytes`、`created_at`。复用前核验对象，历史对象只读。 |
| `snapshot_files` | `(repo_id, commit_id, relative_path)` 主键。通过复合外键关联提交和对象。按 `repo_id, sha256` 建索引以验证引用。 |
| `commit_removals` | `(repo_id, commit_id, relative_path)` 主键，关联提交。保存 `removal_reason`。提交详情以父子快照差异加本表得到删除原因。 |
| `publish_operations` | `operation_id TEXT` 主键。保存 `repo_id`、操作类型、`expected_head`、`target_commit_id`、`state`、`created_at`。状态为 `PREPARED` 或 `COMMITTED`。允许预登记尚未存在的仓库。 |
| `publish_new_objects` | `(operation_id, sha256)` 主键，关联操作日志。保存 `staged_file_id`（卷身份及 128 位文件 ID），用于认领本操作发布的未引用对象。 |

版本序号从 1 递增，初始提交无父提交。HEAD 更新时验证父提交仍是原 HEAD。提交、快照及其删除原因发布后保持不可变。相同内容跨路径、跨提交复用同仓库对象。已发布快照引用的对象需保留。v1 清理限于可认领的事务残留与预览暂存。

## SQLite 初始化与迁移

1. 持有 P6 进程锁后查询 `application_id`、`user_version` 和现有表。空数据库在一个事务中创建 Schema 1、写入 P6 专用 `application_id`（`0x43415643`）和 `user_version=1`，完成外键检查后提交。`version=0` 且已有未知表、应用标识不符或版本高于程序支持时拒绝打开。现有模型库的应用标识和版本保持独立。
2. 现有受支持的旧库先按离线流程生成升级前备份。每个 `n → n+1` 迁移用 `BEGIN IMMEDIATE` 和逐条参数化 SQL 执行，在同一事务内做约束、引用与版本一致性检查，最后更新 `user_version`。迁移失败回滚本步并停止写入，报告失败的版本与备份位置。启动时从实际已提交版本重新识别，P6 恢复日志先在可识别的原 Schema 下清理，未知状态则中止升级。v1 仅交付 Schema 1、版本识别与迁移框架。
3. 迁移验收使用独立旧库夹具，验证提交 ID、HEAD、父提交链和文件哈希保持一致。用测试迁移注入中途失败，检查本步结构和 `user_version` 回滚；未来新增迁移时补真实历史版本夹具。 [SQLite `user_version`](https://www.sqlite.org/pragma.html#pragma_user_version)

## Windows 路径身份与访问边界

- v1 的工作区、数据根和导出位置支持 Windows 本地 NTFS；UNC、映射网络盘、设备路径和重解析点均拒绝。输入根路径须为绝对盘符路径，规范化斜杠和盘符表现。盘符后的冒号、`..`、保留设备名、尾随空格或点和无效字符均拒绝。快照相对路径使用 POSIX 分隔符并保留实际文件名。发现大小写等价的两个相对路径会造成导出冲突时拒绝扫描。
- 打开根目录后用 `GetFileInformationByHandleEx(FileIdInfo)` 取得目录身份，`root_key` 由卷 GUID 与文件 ID 组成。卷由句柄的规范化卷路径取得。路径用于展示和定位。同一在线目录的斜杠、盘符大小写或文件名大小写别名视为同一绑定。若旧路径已离线，允许用户确认将原仓库绑定到移动后的路径，即使文件 ID 一致；事务内唯一性检查排除当前仓库。绑定路径被替换为另一目录时，先标记不可用并要求重新绑定。 [Windows 文件身份](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_id_info)
- 从经验证的本地卷逐级打开目录，用 `CreateFileW` 的 `FILE_FLAG_BACKUP_SEMANTICS` 和 `FILE_FLAG_OPEN_REPARSE_POINT` 检查目录句柄，身份或属性不符立即退出。访问期间持有本次路径的祖先目录句柄，不共享删除。文件读取使用同一个普通文件句柄做分块哈希、拷贝和前后状态检查，读取时不共享写入或删除。祖先目录、根身份和文件句柄最终位置必须处于预期边界，并在发布前复验。导出发布时同样持有并校验目标父目录，暂存区只由应用写入。不得降级为先 `Path.resolve()` 再无检查地打开。 [CreateFileW 打开与共享参数](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
- 根不可读返回 `ROOT_UNAVAILABLE`；重解析点、归属检查失败或不支持的位置按 `UNSAFE_PATH` 处理；扫描中已枚举条目消失、文件被替换、共享冲突或读取不稳定使扫描失败。设备、卷或文件系统无法提供所需身份和语义时拒绝。提交复验发现已确认内容不一致则返回 `STALE_PREVIEW`。设计覆盖普通应用并发与路径替换，不能提供整个外部工程在某个时刻的原子文件系统快照，也不能抵御管理员直接篡改应用数据目录。

## 扫描、差异和确认令牌

1. 校验工作区根存在且可读，按后缀筛选 `STEP/STP/STL`，保留 POSIX 相对路径。分块读文件并计算 SHA-256。按路径排序，汇总新增、修改、删除和未变化。时间和大小可辅助判断文件读取期间是否变化，内容相等以哈希为准。
2. 依照 Windows 路径策略打开和复验各文件。扫描中断或文件不稳定时返回 `SCAN_INCOMPLETE`。仅在完整扫描后判定删除。停用格式导致的移除标记为 `TRACKING_DISABLED`。
3. 在服务进程内签发不透明令牌，绑定操作类型、仓库、当前绑定和候选根目录、HEAD、配置修订号及排序后的文件清单。`commit` 和 `confirm_rebind` 重新验证绑定和清单。更换 HEAD、配置、目录或内容返回 `STALE_PREVIEW`。重启后旧令牌失效。
4. 注册与首次提交共用发布流程，初始备注为「初始化工程」。后续无变化返回 `NO_CHANGES`。重新绑定预览比较候选根目录与当前 HEAD，确认时在事务里检查根目录唯一性并更新绑定，提交历史保持原样。

## 对象发布与崩溃恢复

`locks/instance.lock` 使用 Windows 进程级文件句柄和 `LockFileEx`，锁定固定字节范围并在取得失败时立即返回。持锁范围从首次打开 P6 数据库之前直到任务排空与预览清理结束。第二实例提示 P6 被占用，禁止进入仓库恢复和写入，原模型库仍按自己的启动规则运行。锁文件保留，进程退出由系统关闭句柄并释放锁。进程内按仓库串行化写入，注册另按 `root_key` 串行并受唯一约束保护，重复注册返回 `ROOT_ALREADY_BOUND`。 [Windows `LockFileEx`](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex)

1. 重新枚举受管路径，读取并校验确认过的全量清单。对待写对象，边读边将同一份字节写入暂存并计算哈希。校验读取前后文件状态和最终目录清单，发现不一致中止。工程由外部 CAD 软件写入，v1 通过复验和内容校验检测竞争，无法提供对外部文件系统的跨文件原子快照。用户应先保存工程再提交。
2. `staging/<operation_id>` 与最终对象目录须同卷，并在实际发布前校验句柄的卷身份。校验复用对象和待发布对象，暂存文件 `flush`、`os.fsync` 后持久化 `PREPARED` 和拟发布对象的暂存身份。发布前接受取消并清理。发布开始后使用 Windows `os.rename(staged, final)`；禁止 `os.replace` 或跨卷复制回退。若已存在或在发布瞬间出现目标，打开它校验类型、大小和哈希。验证通过则复用，保留既有对象；校验失败报告 `REPOSITORY_CORRUPT`，禁止覆盖。 [Python 3.11 `os.rename`](https://docs.python.org/3.11/library/os.html#os.rename)
3. 对象就绪后，单个 SQLite 事务写入仓库或提交、对象元数据、完整快照和删除原因，更新 HEAD，同时将操作标为 `COMMITTED`。事务成功后清理暂存和日志。历史读取只看到事务发布后的版本。
4. 写入或重命名失败时保留旧 HEAD，并在数据库状态明确后按 `PREPARED` 规则补偿。SQLite 提交报错且结果不确定时，重新连接查操作与提交状态后决定补偿，状态不可读则留存日志待恢复。启动时也按同一规则重查，每次操作都可重复执行。

```mermaid
sequenceDiagram
    participant S as 版本服务
    participant F as NTFS 对象区
    participant D as SQLite
    S->>F: 写暂存并校验哈希及身份
    S->>D: 持久化 PREPARED 和拟发布对象
    S->>F: 同卷禁止覆盖重命名
    alt 目标已存在
        S->>F: 校验后复用或返回仓库损坏
    else 目标不存在
        F-->>S: 返回已发布
    end
    S->>D: 同事务写对象和快照、推进 HEAD、标记 COMMITTED
    D-->>S: 提交结果
    S->>F: 清理本次暂存
```

| 日志与现场 | 处理结果 |
| --- | --- |
| `PREPARED` 且无对应提交 | 逐项核对最终对象文件身份等于登记的暂存身份，且数据库无任何已发布快照引用，两个条件同时满足才可清理最终对象。另清理本次暂存。目标早已存在或抢先创建时身份不同，保留该对象。 |
| `COMMITTED` 且对应提交存在 | 保留全部已发布内容，仅清理该操作的暂存和日志。 |
| 状态互相矛盾或清理失败 | 保留日志及未能确认归属的对象，记录问题，阻止有关写入直至重试或排查。已提交对象缺失或损坏以 `REPOSITORY_CORRUPT` 报告。 |

正常实现由进程锁及仓库锁阻止同仓的并行写。禁止覆盖分支仍需测试，防止错误地依赖「先检查再重命名」。v1 对进程崩溃恢复作验收，整机断电耐久性单独记录为未验证。

## 历史查询、导出与预览

- 历史按版本序号降序读取。提交详情按父子快照计算变化。任意两个提交按基准到目标方向比较。按仓库和提交 ID 联合查找。工程目录不可访问时仍从库内快照读取历史。
- 整版导出与选择文件导出共用一个流程。先检查新目标目录、全部请求路径和对象；再在目标同卷的临时目录分块写入、校验每个文件的哈希并禁止覆盖地发布目标。目标并发出现时返回 `EXPORT_CONFLICT`。取消和失败仅清理应用创建的本次临时目录。完整性检查报告问题项，受损版本的导出失败。
- 导出沿用 Windows 路径策略，拒绝写入已绑定工程及应用存储。临时导出目录创建在经校验的目标父目录下，发布同样使用禁止覆盖的 Windows `os.rename`。
- 预览按准确的 `repo_id`、来源 `commit_id` 和路径加载。校验对象哈希后生成保留原扩展名的临时副本，并登记 `preview_id`。创建失败或取消时自行回收；收到 `release_preview` 时幂等释放。运行中只清理本会话且已释放的文件；恢复时在独占锁保护下清理已退出会话的遗留文件。

## 离线备份与恢复

1. 关闭使用该根的应用，维护进程取得相同独占锁。确认无在途操作，先完成恢复和完整性检查。维持锁直到备份或恢复结束。P5 模型库与 P6 分别备份。
2. 在临时备份目录使用 SQLite `Connection.backup()` 生成一致数据库文件，按数据库的对象清单复制 `repositories/` 中被登记且引用的对象，并校验大小和 SHA-256。生成含应用标识、Schema 版本、仓库 ID 和对象清单的备份清单。全部校验后交付备份目录；暂存、预览、运行锁和无引用对象不纳入备份。 [SQLite 备份机制](https://www.sqlite.org/backup.html)
3. 恢复到新的空 P6 根，校验 Schema、外键、HEAD、快照关系以及引用对象的文件和哈希，验证通过后通过配置指向恢复根。保留原根供回切。数据库引用的对象缺失或内容不符时拒绝启用恢复根；根内有无登记或无引用对象时报告并保留供排查，禁止按目录扫描直接清理。恢复到另一台机器时工程目录可能离线，历史仍可读，用户重新绑定后才恢复扫描工作。

## 实现顺序

先完成 SQLite、路径与对象存储单元，再完成注册到历史导出的闭环。随后补重新绑定、类型配置、比较和完整性检查，最后打通预览资源释放、取消及故障恢复。详见 [P6 验收方案](P6-TEST-PLAN.md)。
