# CADModelLibrary Phase 3.1 公共接口审核

任务编号 Phase 3.1 · AI A · 待项目总控审核

## 1. 当前项目架构分析

项目是本地、离线、单用户 CAD 模型库。已定架构为 `UI → Service → Repository / Core`，由 `app.py` 组装依赖。前端通过 `ModelServicePort` 使用业务能力，后端通过注入的 `CadLoaderPort` 调用 CAD 校验。SQLite 记录元数据和相对路径，原始模型及缩略图由存储层管理。

已核对 `AGENTS.md`、`docs/PRODUCT.md`、`docs/ARCHITECTURE.md`、`docs/INTERFACES.md`、`docs/DEVELOPMENT_PLAN.md`、`docs/ENVIRONMENT.md`、历史任务书 `docs/tasks/P2-BASELINE.md` 和后端契约测试源码。以本轮 Phase 3.1 任务书确定审核范围。

当前代码仍是 Phase 2 骨架。公共类型、端口和异常已有定义。`models/`、`services/` 只有包声明，`repositories/database.py` 只有预留说明，尚无连接工厂、数据库表、Repository 实现或业务服务。当前组装入口 `app.main() -> int` 打印骨架提示并返回 0。它是启动入口，和下文的业务端口用途不同。

## 2. 已有公共接口清单

### 数据类型

`ModelFormat = Literal['step', 'stl']`。以下四个 dataclass 均为 `frozen=True`。

| 类型 | 构造字段，按定义顺序 |
| --- | --- |
| `ModelRecord` | `id: int`、`name: str`、`format: ModelFormat`、`file_path: str`、`thumbnail_path: str \| None`、`description: str`、`category_id: int \| None`、`tags: tuple[str, ...]`、`sha256: str`、`size_bytes: int`、`created_at: str`、`updated_at: str`。全部为必传字段。 |
| `Category` | `id: int`、`name: str`。均为必传字段。 |
| `ModelMetadata` | `name: str`、`description: str = ''`、`category_id: int \| None = None`、`tags: tuple[str, ...] = ()`。 |
| `SearchQuery` | `keyword: str = ''`、`category_id: int \| None = None`、`tags: tuple[str, ...] = ()`、`format: ModelFormat \| None = None`。 |

`ModelRecord.file_path` 和非空 `thumbnail_path` 是相对数据根的 POSIX 路径字符串。时间字段采用 UTC ISO 8601。公开标签的表示为名称字符串，当前没有公开 `Tag` 类型。

### Protocol 与公共方法

| 端口 | 方法签名（省略 `self`） | 行为 |
| --- | --- | --- |
| `ModelServicePort` | `import_model(source: Path, metadata: ModelMetadata) -> ModelRecord` | 校验并导入源文件副本，返回持久化记录。 |
| | `list_models(query: SearchQuery = SearchQuery()) -> list[ModelRecord]` | 按条件查询，空结果返回空列表。 |
| | `get_model(model_id: int) -> ModelRecord` | 读取指定模型元数据。 |
| | `update_model(model_id: int, metadata: ModelMetadata) -> ModelRecord` | 更新名称、描述、分类及标签。 |
| | `delete_model(model_id: int) -> None` | 删除库内模型及其记录，保留导入源文件。 |
| | `resolve_model_path(model_id: int) -> Path` | 解析库内模型的绝对路径。 |
| | `resolve_thumbnail_path(model_id: int) -> Path \| None` | 解析库内缩略图的绝对路径，允许无缩略图。 |
| | `set_thumbnail(model_id: int, png_path: Path) -> ModelRecord` | 复制 PNG 到库内专属路径并登记。 |
| | `export_model(model_id: int, destination: Path) -> Path` | 导出副本。参数为完整目标文件路径，默认拒绝覆盖。 |
| | `list_categories() -> list[Category]` | 列出分类。 |
| | `create_category(name: str) -> Category` | 创建分类并返回记录。 |
| | `list_tags() -> list[str]` | 列出标签名称。 |
| `CadLoaderPort` | `validate(source: Path) -> None` | 校验 CAD 文件，CAD 解析失败用 `CadParseError` 表达。 |

`INTERFACES.md` 另列前端内部建议：`load_polydata(source: Path) -> vtkPolyData`、`generate_thumbnail(source: Path, output: Path) -> Path`，以及预览控件的 `load_model(source: Path)`、`clear()`。文档未声明后两者返回类型。这四项未纳入公共业务端口。

### 异常类型

| 异常 | 继承关系和已有行为 |
| --- | --- |
| `CadLibraryError` | 继承 `Exception`，为公共错误基类。 |
| `ModelNotFoundError` | 继承 `CadLibraryError`，表示指定模型记录不存在。 |
| `DuplicateModelError` | 继承 `CadLibraryError`，声明 `__init__(existing_id: int) -> None`，公开 `existing_id: int`，错误消息含已有模型 ID。 |
| `ValidationError` | 继承 `CadLibraryError`，表示非法文件或参数。 |
| `StorageError` | 继承 `CadLibraryError`，表示受管文件操作失败。 |
| `RepositoryError` | 继承 `CadLibraryError`，表示持久化操作失败。 |
| `CadParseError` | 继承 `CadLibraryError`，表示 CAD 文件解析失败。 |

除 `DuplicateModelError` 外，其余异常沿用基类构造参数，未声明专用字段。

## 3. 数据库模块职责分析

| 能力 | 设计建议 |
| --- | --- |
| SQLite 初始化 | 由应用注入工作区独立的数据库路径，默认位于数据根的 `database/library.sqlite3`。建议显式初始化、记录 schema 版本，并验证重复启动和不支持的版本。候选表为 `models`、`categories`、`tags`、`model_tags`，最终列与约束另行审核。 |
| 数据库连接 | 连接工厂显式管理生命周期。每线程使用独立连接，每次建立连接后、进入事务前启用并验证外键。SQL 参数值使用绑定参数。底层数据库失败转换为可展示的 `RepositoryError`，保留异常链并避免暴露文件路径或 SQL 参数。 |
| 事务管理 | 由每个写用例控制开始、提交和回滚。一次写用例涉及的 Repository 共用同一连接及事务。例如建立标签、写模型和关联关系需一起提交。返回成功以提交完成为准。 |
| 模型 CRUD | 持久化并重建完整 `ModelRecord`，包括标签名称。元数据更新原子替换标签关联。删除模型时同步删除关联行。分类删除策略以及孤立标签保留策略待确认。 |
| 分类管理 | 支持分类创建、列表及对模型分类引用的校验。分类与模型用可空外键关联。名称唯一性、重名及删除规则待审核。 |
| 标签管理 | 建议使用标签表和多对多关联表，关联键防止同一模型与同一标签重复绑定。支持按名称查询或建立标签，以及批量写入模型关联。标签排序、归一化及独立生命周期待审核。 |
| 多条件模型查询 | 关键词匹配名称或描述，按契约执行基础大小写不敏感匹配。分类、格式、标签与关键词条件按 AND 组合，所有请求标签均须命中。结果按 `updated_at DESC, id DESC` 排序，每个模型仅返回一次。应明确 Unicode 行为、SQL 通配符解释，以及写入时间的统一格式。 |
| SHA-256 重复检查 | 查询哈希用于快速定位已有记录，数据库唯一约束负责关闭检查与写入之间的竞态。写入时若确认命中 SHA-256 唯一约束，需返回契约异常 `DuplicateModelError(existing_id)`。其他约束失败应单独识别。 |
| 缩略图路径更新 | 仅持久化库内相对 POSIX 路径。数据库事务失败时保留旧记录。服务和存储层负责确保旧记录所指向的有效文件也能保留。缩略图为空通过 `None` 表达。 |

## 4. Repository 接口设计建议

下表均为待审的后端内部接口。建议 Repository 实例绑定当前工作单元所用连接，写方法参加现有事务。各方法统一在数据库操作失败时抛 `RepositoryError`，下表列出额外行为。查询的缺失分支采用 `None` 或空列表，按 ID 修改和删除模型而目标不存在时采用 `ModelNotFoundError`，与公开 Service 协议相容。

### ModelRepository

| 建议签名 | 返回值与异常行为 |
| --- | --- |
| `insert(*, name: str, description: str, category_id: int \| None, tag_ids: tuple[int, ...], format: ModelFormat, file_path: str, sha256: str, size_bytes: int, created_at: str) -> ModelRecord` | 同事务写入模型及标签关联，初始缩略图为空，初始 `updated_at` 与 `created_at` 相同。重复哈希抛带已有 ID 的 `DuplicateModelError`。外键拒绝按持久化失败处理，服务需先验证调用者提交的分类。 |
| `get_by_id(model_id: int) -> ModelRecord \| None` | 返回完整记录，查无记录返回 `None`。 |
| `find_by_sha256(sha256: str) -> ModelRecord \| None` | 返回同哈希记录，无命中返回 `None`。 |
| `search(query: SearchQuery) -> list[ModelRecord]` | 返回去重且按契约排序的完整记录，无命中返回空列表。 |
| `update_metadata(model_id: int, *, name: str, description: str, category_id: int \| None, tag_ids: tuple[int, ...], updated_at: str) -> ModelRecord` | 原子更新元数据及标签关联，保留文件身份字段。模型不存在时抛 `ModelNotFoundError`，约束错误按持久化失败处理。 |
| `delete(model_id: int) -> None` | 删除模型行及关联行。模型不存在时抛 `ModelNotFoundError`。 |
| `update_thumbnail_path(model_id: int, thumbnail_path: str, *, updated_at: str) -> ModelRecord` | 更新已验证的相对路径及传入的时间。模型不存在时抛 `ModelNotFoundError`。当前建议仅支持登记路径，清空操作与缩略图更新是否推进业务排序时间均待确认。 |

### CategoryRepository

| 建议签名 | 返回值与异常行为 |
| --- | --- |
| `list_all() -> list[Category]` | 返回分类记录列表。 |
| `get_by_id(category_id: int) -> Category \| None` | 用于查找分类和验证引用。不存在时返回 `None`，由 Service 根据使用场景决定是否抛 `ValidationError`。 |
| `create(name: str) -> Category` | 接收已验证的名称并返回新记录。如果最终采用名称唯一约束，碰到约束时先报告持久化冲突，重名是否作为用户输入错误由总控确认。 |

### TagRepository

| 建议签名 | 返回值与异常行为 |
| --- | --- |
| `list_names() -> list[str]` | 返回名称列表。孤立标签的可见性与列表排序待确认。 |
| `get_or_create_ids(names: tuple[str, ...]) -> dict[str, int]` | 接收经 Service 归一化的名称，返回名称到内部 ID 的映射。空输入返回空字典。已有名称复用 ID，并发遇到同一名称时按最终唯一策略处理。操作参加模型写事务。 |

模型标签关联随模型记录一起持久化，标签名称到 ID 的映射由 TagRepository 负责。分类和标签的独立重命名、删除操作留待生命周期规则确定后设计。

## 5. Service 与 Repository 的边界

- **Repository** 负责 SQL、约束处理、记录映射及用于回滚的数据库操作。模型持久化按事务聚合处理。内部 ID、连接和数据库行类型留在后端。
- **Service** 实现现有公开端口，验证参数、归一化名称和格式、协调 CAD 校验与存储、定义写用例事务范围，并对外保持约定错误类型。模型查询缺失时将内部 `None` 转换为 `ModelNotFoundError`。重复导入把 `DuplicateModelError.existing_id` 提供给调用方。
- **UI** 通过 `ModelServicePort` 读取和修改模型，由服务解析绝对路径。UI 不直接调用 Repository、执行 SQL 或拼接受管路径。
- **文件系统** 中模型复制、哈希计算、路径校验、暂存、删除和导出由 `core/storage` 等组件执行，Service 编排补偿。数据库模块负责 SQLite 文件连接和初始化。若缩略图采用固定目标路径，覆盖前应保全旧文件并在数据库失败时恢复，或待审核后采用可切换的文件路径策略。SQLite 回滚无法还原文件操作。

## 6. 发现的接口冲突

| 检查项 | 结论与影响 |
| --- | --- |
| `contracts.py` 和 `INTERFACES.md` 中的声明 | 4 个 dataclass、类型别名、2 个 Protocol 和 13 个方法的参数、默认值及返回类型一致。异常类与文档列出的类型和重复 ID 字段一致。 |
| 本报告提出的 Repository 签名 | 作为后端内部接口，与现有公开签名可并存。内部 `None`、标签 ID、相对路径和写入时间通过 Service 映射。若直接暴露给 UI，则会改变按 ID 取模型的错误行为、公开标签表示及缩略图接口的路径语义。 |
| 重复导入的跨文档表述 | `ARCHITECTURE.md` 写“拒绝重复导入并返回已有记录”，而 `INTERFACES.md` 要求抛 `DuplicateModelError(existing_id)`。若架构文字指函数直接返回已有记录，两者语义冲突。建议总控确认以契约异常表达重复，调用方需要已有详情时再用 `get_model(existing_id)` 查询。该解释无需迁移公开签名。 |
| 分类标签完整管理 | `PRODUCT.md` 将完整管理列为 P1，当前公开端口只有列出分类、创建分类和列出标签。模型标签可通过模型元数据维护，但独立标签和分类的重命名、删除等公开能力仍缺口。若总控批准扩展，需协调 B 同步更新模拟服务、调用方和契约测试，再冻结新版接口。 |
| 冻结口径 | `contracts.py` 模块说明使用“Frozen”，`INTERFACES.md` 仍写“拟冻结”。属于基线状态用语差异，建议总控明确 v0.1 冻结状态，本报告以现有定义比对。 |

## 7. 尚未确定的问题

- Schema 版本、升级策略、索引、连接生命周期与忙锁处理，以及事务管理入口的最终签名。
- 分类与标签名称是否大小写等价、如何处理重名与空名称、如何排序，以及分类删除时模型归属和孤立标签的处理。
- 关键词是否将 `%` 和 `_` 当普通字符，Unicode 大小写匹配的边界、重复筛选标签的处理，以及无效分类筛选值的行为。当前 `category_id=None` 表达无分类过滤，没有单独的“仅查未分类”字段。
- `updated_at` 的精度及统一文本格式，以及缩略图登记是否推进更新时间。删除及缩略图切换遇到运行中断时的恢复范围待定。
- 重复哈希、外键及唯一约束异常的精确映射，及是否需要仅供后端内部使用的错误细分。
- 审核通过后应在临时 SQLite 数据库验证初始化、回滚、外键、并发重复、组合查询及缩略图旧记录保全。本轮只做静态审核，未运行 pytest、编译检查或 SQLite 实验，未重新核验 AgentLearning 运行环境。

## 8. Git 分支及工作区状态

| 项目 | 核验结果 |
| --- | --- |
| 工作区及 Git 根目录 | `D:\SchoolWork\project\CADModelLibrary-Backend` |
| 分支、基线提交 | `dev/backend`，`d555b79` |
| 审核开始时 | 工作区干净。 |
| 报告落盘后 | 仅本报告为未跟踪文件。 |
| 文件与接口变化 | 按任务末尾的交付要求新增本报告，现有代码、公共契约、基线文档及依赖均无变更。 |
| 核验命令 | `git rev-parse --show-toplevel`、`git rev-parse --short HEAD`、`git --no-optional-locks status --short --branch --untracked-files=all`，以及 `rg` 和 `Get-Content` 静态检查。 |
| 本轮提交 | 无。 |

本报告提交项目总控审核。Repository 签名、数据库策略和未决业务语义均为待审建议。
