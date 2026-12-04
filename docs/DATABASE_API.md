# CADModelLibrary 数据库 API

Phase 3.3-A01 · AI A · 后端接口 v0.2 送审稿 · 公共契约仍为 v0.1

数据库表、异常映射、文件恢复和待决策略见 [DATABASE_DESIGN.md](DATABASE_DESIGN.md)。类型沿用 [INTERFACES.md](INTERFACES.md) 与 `cad_library.contracts`。本文件中的示例用于约定调用方式。

## 1. 接口版本与调用边界

| 层级 | 接口 | 调用约束 |
| --- | --- | --- |
| 跨模块公共契约 v0.1 | `ModelServicePort`、`CadLoaderPort`、`ModelRecord`、`Category`、`ModelMetadata`、`SearchQuery`、`ModelFormat` 和既有异常 | UI 与业务调用方通过 `ModelServicePort` 使用模型库。B 提供 `CadLoaderPort` 实现，后端 Service 调用其校验能力。 |
| 后端内部契约 v0.2 | `Database`、读写会话及三个 Repository | 组装根可构造并初始化 Database，A 的 Service 可开启工作单元并调用 Repository，后端测试可使用这些接口。分类与标签管理方法暂无公开入口。 |
| 私有实现 | SQLite 连接与游标、SQL、行映射、物理表及索引、迁移、日志和 SQLite 附属文件 | 仅数据库模块内部使用。Service 可依赖接口和受权会话属性。UI、AI B、CAD、渲染、Storage 均不可依赖这些实现或直接取得会话。 |

接口版本和物理 Schema 版本分别管理。物理 Schema 推荐以 `user_version=1` 起步。有破坏性的签名、语义、错误或事务变更须先说明原因、影响、兼容窗口及迁移办法。后端接口由总控和 A 审核，影响跨模块公共契约时加上 B，并同步更新契约、调用方、模拟实现和测试。Schema 变更还须审查数据迁移和回滚验证。

### 公共端口与 Repository 的边界

下表按 `src/cad_library/contracts.py` 原签名列出方法，含 `self` 和默认参数。返回值的业务语义和预计领域异常来自 `INTERFACES.md` 及当前设计映射，Python Protocol 本身不声明异常。所有列出的异常均继承 `CadLibraryError`，数据库驱动异常由 A 在后端转换。

| 端口 | 实际签名 | 调用者 | 返回值 | 预计领域异常 |
| --- | --- | --- | --- | --- |
| `ModelServicePort` | `import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord` | B 的 UI、其他业务调用者 | 本次成功导入并提交的新记录 | `ValidationError`、`DuplicateModelError(existing_id)`、`CadParseError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]` | B 的 UI、其他业务调用者 | 按规则筛选并排序的列表，未命中为空 | `ValidationError`、`RepositoryError` |
| `ModelServicePort` | `get_model(self, model_id: int) -> ModelRecord` | B 的 UI、其他业务调用者 | 指定模型完整记录 | `ModelNotFoundError`、`ValidationError`、`RepositoryError` |
| `ModelServicePort` | `update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord` | B 的 UI、其他业务调用者 | 已提交的完整记录 | `ModelNotFoundError`、`ValidationError`、`RepositoryError` |
| `ModelServicePort` | `delete_model(self, model_id: int) -> None` | B 的 UI、其他业务调用者 | 无返回值；主删除已提交，提交后清理可以重试 | `ModelNotFoundError`、`ValidationError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `resolve_model_path(self, model_id: int) -> Path` | B 的 UI 或预览业务调用者 | 经校验的库内模型绝对路径 | `ModelNotFoundError`、`ValidationError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `resolve_thumbnail_path(self, model_id: int) -> Path \| None` | B 的 UI 或预览业务调用者 | 库内缩略图绝对路径；未登记时为 `None` | `ModelNotFoundError`、`ValidationError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord` | B 的缩略图登记流程、其他业务调用者 | 缩略图路径已更新且提交的记录 | `ModelNotFoundError`、`ValidationError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `export_model(self, model_id: int, destination: Path) -> Path` | B 的 UI、其他业务调用者 | 导出副本的目标路径 | `ModelNotFoundError`、`ValidationError`、`StorageError`、`RepositoryError` |
| `ModelServicePort` | `list_categories(self) -> list[Category]` | B 的 UI、其他业务调用者 | 分类列表 | `RepositoryError` |
| `ModelServicePort` | `create_category(self, name: str) -> Category` | B 的 UI、其他业务调用者 | 已提交的分类记录 | `ValidationError`、`RepositoryError` |
| `ModelServicePort` | `list_tags(self) -> list[str]` | B 的 UI、其他业务调用者 | 标签名称列表 | `RepositoryError` |
| `CadLoaderPort` | `validate(self, source: Path) -> None` | A 的 Service 调用；B 提供实现 | 无返回值，正常返回表示校验成功 | `ValidationError`（非法输入）、`CadParseError`（CAD 校验或解析失败） |

- B 的跨模块依赖限于这两个端口及其公共数据类型、领域异常。UI 使用 `ModelServicePort`；B 实现由 A 注入调用的 `CadLoaderPort`。Qt、VTK、OCP 类型、SQLite、SQL、连接、会话和 Repository 均不出现在 B 依赖的公开签名中。B 的模拟 Service 与真实 Service 使用相同契约。
- Repository 接收受管相对路径、规范化哈希和后端标签 ID，返回持久化记录或内部查询缺失值。Service 负责业务验证、异常映射、对外提供绝对路径，以及协调文件日志和提交。UI 不获知数据库会话、表名或文件日志状态；组装根负责注入依赖。
- `SearchQuery.category_id=None` 表示不按分类过滤。若 UI 需要“仅未分类”，在未新增公共字段前，通过 `list_models` 执行其他条件后保留 `record.category_id is None`。该过滤保持结果顺序；扩展数据库端筛选的迁移影响见 [DATABASE_DESIGN.md](DATABASE_DESIGN.md) 第 4 节。

## 2. 工作单元与通用规则

- 组装根在启动时通过内部构造签名 `Database(data_root: Path, *, busy_timeout_ms: int = 3000)` 注入本工作区已解析的数据根。超时须是非负且受支持的整数，参数非法用 `ValidationError`。构造只保存配置。数据库路径由此推导为 `data_root / "database" / "library.sqlite3"`，由 `initialize()` 首次建库。
- 组装根在初始化前取得该库的 OS 级排他所有权并保持到所有会话结束。文件用例及恢复另共享进程内文件互斥区；先持文件互斥再打开 SQLite 写事务。锁文件、操作日志与恢复流程见 [DATABASE_DESIGN.md](DATABASE_DESIGN.md) 第 5、8 节。
- 选择上下文管理器返回会话，因为一次用例可能同时用到多个 Repository，且调用者需要明确何时提交成功。读写会话分别提供 `models`、`categories`、`tags` 三个属性，属性对应 Repository 的读视图或完整接口。绑定的连接从创建、使用到关闭均留在同一线程和会话。离开上下文后访问会话或 Repository 抛 `RepositoryError`，已取得的返回值仍可使用。
- `connect()` 开启读事务，在首次查询确定快照。退出结束读事务并关闭连接。读视图和 SQLite `query_only` 同时防止写入。`transaction()` 以 `BEGIN IMMEDIATE` 开始写事务，正常退出自动提交，任何异常触发回滚。会话内需要读取时直接调用当前 Repository 的读方法。禁止在同一用例内嵌套或另开工作单元来共享写入。
- 失败的写方法标记会话仅可回滚，即使调用者捕获异常，退出时也会回滚并抛 `RepositoryError`。原异常若继续传播则保留其类型和链。提交失败不返回成功，提交状态不明时按设计文档恢复。Repository 不自行提交、自动重放或接管文件操作。工作单元、数据库与错误返回遵循设计文档第 5、6、9 节。
- 名称、路径、哈希、ID 和时间的约束见设计文档。Service 先验证外部输入，内部方法仍拒绝非法参数。模型查询缺失返回 `None`，由 Service 在公开按 ID 接口转换为 `ModelNotFoundError`。分类或标签维护方法采用现有 `ValidationError` 表达可预期的重名及目标不存在。无新增公开异常。
- 标签的重命名和删除使用内部 ID。V1 接口可通过 `get_or_create_ids()` 为模型写入解析 ID，该方法有创建副作用。将来如开放独立管理界面，应先定义只读身份查询和新的业务入口；不能借用此写方法探测是否存在标签。

## 3. 接口定义表

### Database

服务层和组装根只接触工作单元。连接对象留在数据库模块内。

#### Database.initialize

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `initialize()` |
| 所属模块 | `Database` |
| 功能描述 | 创建或验证库，按版本迁移。 |
| 输入参数 | 无。库位置由实例配置提供。 |
| 返回类型 | None |
| 异常类型 | RepositoryError：路径、连接、锁、应用标识、版本、结构或迁移失败。 |
| 是否有副作用 | 可能建库、设置日志模式、创建或迁移表和索引。已是有效版本时无需迁移。 |
| 事务要求 | 自行管理显式写事务与关闭连接；业务工作单元启动前执行。 |
| 调用权限 | 应用组装根、后端初始化测试。 |

#### Database.connect

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `connect()` |
| 所属模块 | `Database` |
| 功能描述 | 进入时打开只读工作单元；退出时结束读事务、关闭连接。 |
| 输入参数 | 无。 |
| 返回类型 | AbstractContextManager[ReadSession] |
| 异常类型 | RepositoryError：连接、会话配置、版本、BEGIN 或结束事务失败。调用体的领域异常原样传播。 |
| 是否有副作用 | 只读业务数据，可持有短期读快照和读锁。 |
| 事务要求 | 会话内使用同一个显式读事务；第一次查询建立快照；启用 query_only。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### Database.transaction

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `transaction()` |
| 所属模块 | `Database` |
| 功能描述 | 进入时打开写工作单元；正常退出时提交，异常或仅可回滚时回滚，始终关闭连接。 |
| 输入参数 | 无。 |
| 返回类型 | AbstractContextManager[WriteSession] |
| 异常类型 | RepositoryError：连接、配置、锁、版本、BEGIN、COMMIT、ROLLBACK 或会话已标记仅可回滚。调用体的领域异常原样传播。 |
| 是否有副作用 | 可写数据库并持有写锁；提交改变可见状态。 |
| 事务要求 | BEGIN IMMEDIATE；工作单元内所有 Repository 共享事务。禁止嵌套调用、跨线程使用或自行提交。 |
| 调用权限 | AI A 的 Service、后端测试。 |

### ModelRepository

所有读取返回已脱离会话的公共记录；搜索规则见数据库设计第 4 节。

#### ModelRepository.insert

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `insert(*, name, description, category_id, tag_ids, format, file_path, sha256, size_bytes, created_at)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 插入模型并建立完整标签关联。初始化 thumbnail_path 为 None、updated_at 为 created_at。 |
| 输入参数 | name: str；description: str；category_id: int 或 None；tag_ids: tuple[int, ...]；format: ModelFormat；file_path: str；sha256: str；size_bytes: int；created_at: str。输入需已归一，标签 ID 唯一。 |
| 返回类型 | ModelRecord |
| 异常类型 | DuplicateModelError(existing_id)：仅已确认 SHA-256 冲突。ValidationError：参数不符合输入约束。RepositoryError：写入、路径唯一性、无效持久化引用或其他持久化失败。 |
| 是否有副作用 | 新增模型和关联行。 |
| 事务要求 | 必须为当前写工作单元；与标签建立同事务；只在外层提交成功后交付结果。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.get_by_id

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `get_by_id(model_id)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 按主键读取一条模型及完整标签。 |
| 输入参数 | model_id: int，正整数。 |
| 返回类型 | ModelRecord 或 None。合法 ID 不存在时为 None。 |
| 异常类型 | ValidationError：ID 非法。RepositoryError：数据库或映射错误。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元；模型与标签使用同一快照。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.find_by_sha256

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `find_by_sha256(sha256)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 按标准 SHA-256 摘要查询完整模型，用于快速去重等查找。 |
| 输入参数 | sha256: str，64 位小写十六进制。 |
| 返回类型 | ModelRecord 或 None。未命中时为 None。 |
| 异常类型 | ValidationError：摘要形状非法。RepositoryError：查询或映射失败。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元。读预查结果可能过时，最终以写入时的唯一约束为准。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.search

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `search(query)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 组合筛选，返回完整模型和全部标签。多标签全部匹配，按 updated_at DESC、id DESC。 |
| 输入参数 | query: SearchQuery。合法但不存在的分类或标签得空列表。 |
| 返回类型 | list[ModelRecord] |
| 异常类型 | ValidationError：查询值非法。RepositoryError：查询或映射失败。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元；筛选与标签回填使用同一快照。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.update_metadata

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `update_metadata(model_id, *, name, description, category_id, tag_ids, updated_at)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 更新元数据并整体替换标签关联。空标签元组清空模型关联，标签库保留。 |
| 输入参数 | model_id: int；name: str；description: str；category_id: int 或 None；tag_ids: tuple[int, ...]；updated_at: str。传入值按设计约束归一。 |
| 返回类型 | ModelRecord |
| 异常类型 | ModelNotFoundError：模型不存在。ValidationError：参数或时间非法。RepositoryError：引用约束、写入或映射失败。 |
| 是否有副作用 | 更新模型及其关联行。保留原文件身份字段和缩略图路径。 |
| 事务要求 | 当前写工作单元；模型改动、建标签和关联替换整体提交。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.delete

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `delete(model_id)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 删除模型行，级联删除其关联，保留标签和分类。 |
| 输入参数 | model_id: int，正整数。 |
| 返回类型 | None |
| 异常类型 | ModelNotFoundError：模型不存在。ValidationError：ID 非法。RepositoryError：删除失败。 |
| 是否有副作用 | 删除行和关联；文件由 Service 在提交后协调清理。 |
| 事务要求 | 当前写工作单元。若需文件信息，在同一事务先 get_by_id。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### ModelRepository.update_thumbnail_path

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `update_thumbnail_path(model_id, thumbnail_path)` |
| 所属模块 | `ModelRepository` |
| 功能描述 | 只更新缩略图路径，返回完整模型；本稿推荐保持 updated_at。 |
| 输入参数 | model_id: int；thumbnail_path: str，已校验的非空 thumbnails/ 相对 POSIX 路径。 |
| 返回类型 | ModelRecord |
| 异常类型 | ModelNotFoundError：模型不存在。ValidationError：输入路径或 ID 形状非法。RepositoryError：路径唯一性、写入或映射失败。 |
| 是否有副作用 | 更新数据库指针；文件不会由 Repository 移动或覆盖。 |
| 事务要求 | 当前写工作单元；在提交前由 Storage 发布新文件，旧文件保留到提交确认。 |
| 调用权限 | AI A 的 Service、后端测试。 |

### CategoryRepository

用正整数 ID 标识单级分类。删除采用待总控批准的解除分类方案。

#### CategoryRepository.list_all

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `list_all()` |
| 所属模块 | `CategoryRepository` |
| 功能描述 | 按名称 BINARY 升序返回全部分类。 |
| 输入参数 | 无。 |
| 返回类型 | list[Category] |
| 异常类型 | RepositoryError：查询或映射失败。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### CategoryRepository.get_by_id

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `get_by_id(category_id)` |
| 所属模块 | `CategoryRepository` |
| 功能描述 | 查找分类并支持 Service 验证模型分类引用。 |
| 输入参数 | category_id: int，正整数。 |
| 返回类型 | Category 或 None。不存在时为 None。 |
| 异常类型 | ValidationError：ID 非法。RepositoryError：查询或映射失败。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元；用于写入前校验时与写操作同事务。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### CategoryRepository.create

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `create(name)` |
| 所属模块 | `CategoryRepository` |
| 功能描述 | 建立分类并返回分类记录。 |
| 输入参数 | name: str，已去首尾空白的非空名称。 |
| 返回类型 | Category |
| 异常类型 | ValidationError：非法名称或已存在同名分类。RepositoryError：其他写入或映射失败。 |
| 是否有副作用 | 新增一行分类。 |
| 事务要求 | 当前写工作单元；由数据库唯一约束最终判定重名。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### CategoryRepository.rename

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `rename(category_id, name)` |
| 所属模块 | `CategoryRepository` |
| 功能描述 | 替换分类名称，ID 和现有模型引用保持；改为当前名称视为成功。 |
| 输入参数 | category_id: int，正整数；name: str，已归一的新名称。 |
| 返回类型 | Category |
| 异常类型 | ValidationError：输入非法、目标不存在或名称被其他分类使用。RepositoryError：其他写入或映射失败。 |
| 是否有副作用 | 可能更新分类名称。 |
| 事务要求 | 当前写工作单元。 |
| 调用权限 | AI A 的后端分类管理用例、后端测试。当前无公开业务入口。 |

#### CategoryRepository.delete

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `delete(category_id)` |
| 所属模块 | `CategoryRepository` |
| 功能描述 | 删除分类，原属模型解除分类并保持其余元数据。 |
| 输入参数 | category_id: int，正整数。 |
| 返回类型 | None |
| 异常类型 | ValidationError：ID 非法或目标不存在。RepositoryError：数据库删除或外键动作失败。 |
| 是否有副作用 | 删除分类，关联模型的 category_id 设为 NULL；文件和标签保留。 |
| 事务要求 | 当前写工作单元；外键动作与分类删除一起提交。 |
| 调用权限 | AI A 的后端分类管理用例、后端测试。当前无公开业务入口。 |

### TagRepository

标签身份以内部正整数 ID 标识；业务公开层仍使用名称。

#### TagRepository.list_names

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `list_names()` |
| 所属模块 | `TagRepository` |
| 功能描述 | 按名称 BINARY 升序返回全部标签，包括未使用标签。 |
| 输入参数 | 无。 |
| 返回类型 | list[str] |
| 异常类型 | RepositoryError：查询或映射失败。 |
| 是否有副作用 | 无持久化副作用。 |
| 事务要求 | 当前读或写工作单元。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### TagRepository.get_or_create_ids

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `get_or_create_ids(names)` |
| 所属模块 | `TagRepository` |
| 功能描述 | 复用已有同名标签并创建缺失标签。重复输入合并，空输入返回空字典。 |
| 输入参数 | names: tuple[str, ...]，名称均已按同一规则归一。 |
| 返回类型 | dict[str, int]，键为归一后名称。 |
| 异常类型 | ValidationError：任一名称非法。RepositoryError：查询、创建、映射或一致性校验失败。 |
| 是否有副作用 | 可能新增标签行；不改变模型关联。 |
| 事务要求 | 当前写工作单元；按名称唯一约束定向处理冲突。用于模型修改时与模型及关联的写入同事务。 |
| 调用权限 | AI A 的 Service、后端测试。 |

#### TagRepository.rename

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `rename(tag_id, name)` |
| 所属模块 | `TagRepository` |
| 功能描述 | 保持 ID 和模型关联，更新标签名称；改为当前名称视为成功。 |
| 输入参数 | tag_id: int，正整数；name: str，已归一的新名称。 |
| 返回类型 | str，持久化后的名称。 |
| 异常类型 | ValidationError：输入非法、目标不存在或名称被其他标签使用。RepositoryError：其他持久化失败。 |
| 是否有副作用 | 可能更新名称；受关联模型的 tags 在读取时显示新名称。 |
| 事务要求 | 当前写工作单元。 |
| 调用权限 | AI A 的后端标签管理用例、后端测试。当前无公开业务入口。 |

#### TagRepository.delete

| 项目 | 内容 |
| --- | --- |
| 方法名称 | `delete(tag_id)` |
| 所属模块 | `TagRepository` |
| 功能描述 | 显式删除标签，级联解除该标签与所有模型的关联。 |
| 输入参数 | tag_id: int，正整数。 |
| 返回类型 | None |
| 异常类型 | ValidationError：ID 非法或目标不存在。RepositoryError：数据库删除或外键动作失败。 |
| 是否有副作用 | 删除标签及其关联行，保留模型和文件。 |
| 事务要求 | 当前写工作单元；外键动作与标签删除一起提交。 |
| 调用权限 | AI A 的后端标签管理用例、后端测试。当前无公开业务入口。 |

## 4. Python Protocol 签名

以下为类型契约示例。Repository 的读部分可以在读写会话中复用。使用属性可让类型检查区分读写视图。

```python
from contextlib import AbstractContextManager
from typing import Protocol

from cad_library.contracts import Category, ModelFormat, ModelRecord, SearchQuery


class ModelReader(Protocol):
    def get_by_id(self, model_id: int) -> ModelRecord | None: ...
    def find_by_sha256(self, sha256: str) -> ModelRecord | None: ...
    def search(self, query: SearchQuery) -> list[ModelRecord]: ...


class ModelRepository(ModelReader, Protocol):
    def insert(
        self, *, name: str, description: str, category_id: int | None,
        tag_ids: tuple[int, ...], format: ModelFormat, file_path: str,
        sha256: str, size_bytes: int, created_at: str,
    ) -> ModelRecord: ...
    def update_metadata(
        self, model_id: int, *, name: str, description: str,
        category_id: int | None, tag_ids: tuple[int, ...], updated_at: str,
    ) -> ModelRecord: ...
    def delete(self, model_id: int) -> None: ...
    def update_thumbnail_path(
        self, model_id: int, thumbnail_path: str,
    ) -> ModelRecord: ...


class CategoryReader(Protocol):
    def list_all(self) -> list[Category]: ...
    def get_by_id(self, category_id: int) -> Category | None: ...


class CategoryRepository(CategoryReader, Protocol):
    def create(self, name: str) -> Category: ...
    def rename(self, category_id: int, name: str) -> Category: ...
    def delete(self, category_id: int) -> None: ...


class TagReader(Protocol):
    def list_names(self) -> list[str]: ...


class TagRepository(TagReader, Protocol):
    def get_or_create_ids(self, names: tuple[str, ...]) -> dict[str, int]: ...
    def rename(self, tag_id: int, name: str) -> str: ...
    def delete(self, tag_id: int) -> None: ...


class ReadSession(Protocol):
    @property
    def models(self) -> ModelReader: ...
    @property
    def categories(self) -> CategoryReader: ...
    @property
    def tags(self) -> TagReader: ...


class WriteSession(ReadSession, Protocol):
    @property
    def models(self) -> ModelRepository: ...
    @property
    def categories(self) -> CategoryRepository: ...
    @property
    def tags(self) -> TagRepository: ...


class Database(Protocol):
    def initialize(self) -> None: ...
    def connect(self) -> AbstractContextManager[ReadSession]: ...
    def transaction(self) -> AbstractContextManager[WriteSession]: ...
```

## 5. 跨模块调用示例

应用组装根配置并初始化 Database，将其注入 A 的 Service。UI 调用下列左侧的公共业务方法。右侧展示 Service 在请求内部的调用顺序。示意中的 Storage、文件日志、参数归一化和时钟操作按设计文档执行，其名称与签名不在本数据库契约内。

| 入口 | Service 的调用顺序 |
| --- | --- |
| `ModelServicePort.import_model(source, metadata)` | 校验元数据，将源文件复制到 staging，通过 `CadLoaderPort.validate` 校验暂存副本并计算哈希。可在 `db.connect()` 中先调用 `read.models.find_by_sha256(sha256)`。准备唯一受管路径与恢复日志。在 `db.transaction() as tx` 中用 `tx.categories.get_by_id(category_id)` 验证非空分类，再用 `tx.tags.get_or_create_ids(names)` 解析标签，以 `tx.models.insert(...)` 写入模型。Storage 发布暂存文件后退出事务。成功提交才返回记录；失败按日志清理或复核本次文件。 |
| `ModelServicePort.list_models(query)` / `get_model(model_id)` | 在 `db.connect() as read` 内调用 `read.models.search(query)` 或 `read.models.get_by_id(model_id)`，退出后交付完整记录。按 ID 的结果为空时抛 `ModelNotFoundError`。 |
| `ModelServicePort.update_model(model_id, metadata)` | 在 `db.transaction() as tx` 内读取模型并验证其存在，验证非空分类，解析标签 ID，调用 `tx.models.update_metadata(model_id, ..., tag_ids=ids, updated_at=timestamp)`。建立标签与替换关联在同一个事务内。事务退出成功后返回记录。 |
| `ModelServicePort.delete_model(model_id)` | 在 `db.transaction() as tx` 内先从 `tx.models.get_by_id(model_id)` 取得受管路径，登记待清理日志，并调用 `tx.models.delete(model_id)`。提交确认后由 Storage 移入可恢复暂存区并回收，失败时保留重试信息。 |
| `ModelServicePort.set_thumbnail(model_id, png_path)` | Storage 校验并暂存新 PNG，准备唯一相对路径。在 `db.transaction() as tx` 内通过 `tx.models.get_by_id(model_id)` 取得旧路径，持久化操作日志，Storage 发布新文件，随后 `tx.models.update_thumbnail_path(model_id, new_path)` 更新指针。退出成功后返回记录并安排旧文件清理；失败时依据日志保护旧图。 |

同事务共享连接的具体调用形态，以元数据更新为例：

```python
# Service 用例内，name、description、category_id、tag_names 已校验和归一
with db.transaction() as tx:
    previous = tx.models.get_by_id(model_id)
    if previous is None:
        raise ModelNotFoundError("Model does not exist.")
    if category_id is not None and tx.categories.get_by_id(category_id) is None:
        raise ValidationError("Category does not exist.")
    ids_by_name = tx.tags.get_or_create_ids(tag_names)
    updated = tx.models.update_metadata(
        model_id,
        name=name,
        description=description,
        category_id=category_id,
        tag_ids=tuple(ids_by_name.values()),
        updated_at=max(now_utc_text, previous.updated_at),
    )
# 退出时提交成功，Service 才交付结果。
return updated
```

## 6. 兼容性结论

四个 dataclass、两个公开 Protocol 及已有异常保持原签名。无论可选的 SHA-256 预查命中，还是插入时触发哈希唯一约束，导入均抛 `DuplicateModelError(existing_id)`。调用方如需旧记录，可显式调用 `get_model(error.existing_id)`。架构文档同步建议见 [DATABASE_DESIGN.md](DATABASE_DESIGN.md) 末尾。分类与标签维护接口仅在后端定义，新增 UI 功能前须另审公开业务契约。
