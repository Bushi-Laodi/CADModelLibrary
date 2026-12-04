# CADModelLibrary 数据库设计

Phase 3.3-A01 · AI A · 设计稿 v0.2 · 候选 Schema 版本 1 · 待总控批准后实现

接口签名和调用约束见 [DATABASE_API.md](DATABASE_API.md)。本文采用总控已明确的 SQLite、四张核心表、单级分类、标签全局唯一和 SHA-256 去重等原则。尚无既定口径的规则采用第 10 节标记的推荐方案作为送审基线。

## 1. 职责、边界与位置

- `Database` 管理 SQLite 文件的初始化、版本、连接和事务。Repository 执行参数化 SQL、维护约束并将数据映射到公共 dataclass。
- Service 实现 `ModelServicePort`，验证输入、决定事务范围，协调 CAD 校验、哈希和文件操作，并转换用户可见错误。UI、CAD 和渲染模块通过公开端口协作。
- 默认数据库为当前工作区的 `data/database/library.sqlite3`，此工作区对应 `D:\SchoolWork\project\CADModelLibrary-Backend\data\database\library.sqlite3`。组装根从配置注入已解析的数据根，允许每个 worktree 及测试指定独立根目录。应用不依赖启动目录。
- SQLite 的数据库、日志或 WAL 附属文件位于数据库目录。模型、缩略图和文件操作日志分别由存储层管理，数据库仅保存数据根下的相对 POSIX 路径。

## 2. 四张核心表

除标注可空的列外均为非空。业务实体 ID 为 SQLite 生成的正整数，建议采用 `INTEGER PRIMARY KEY AUTOINCREMENT`，避免已提交后又删除的 ID 被新记录复用。文本默认使用 `BINARY` 排序规则。非空文本用 `typeof(column) = 'text'` 防止 BLOB 绕过文本检查；可空文本在非 NULL 分支执行同样检查。

### cad_models

| 字段 | SQLite 类型 | 默认值与约束 | 公共映射 |
| --- | --- | --- | --- |
| `id` | INTEGER | 主键，自动生成，`CHECK(id > 0)` | `ModelRecord.id` |
| `name` | TEXT | 无默认值；非空白检查；Service 先去首尾空白 | `name` |
| `format` | TEXT | `CHECK(format IN ('step', 'stl'))`；`.stp` 在 Service 归一为 `step` | `format` |
| `file_path` | TEXT | UNIQUE；受管相对路径检查，以 `models/` 开头 | `file_path` |
| `thumbnail_path` | TEXT | 可空，默认 NULL；UNIQUE；非空时以 `thumbnails/` 开头并通过路径检查；允许多个 NULL | `thumbnail_path` |
| `description` | TEXT | 默认空字符串，允许空描述 | `description` |
| `category_id` | INTEGER | 可空，默认 NULL；外键到 `categories.id`，推荐 `ON DELETE SET NULL` | `category_id` |
| `sha256` | TEXT | UNIQUE；`CHECK(length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*')` | `sha256` |
| `size_bytes` | INTEGER | `CHECK(typeof(size_bytes) = 'integer' AND size_bytes >= 0)` | `size_bytes` |
| `created_at` | TEXT | UTC ISO 8601 固定格式，形状检查，无数据库默认值 | `created_at` |
| `updated_at` | TEXT | 同上；`CHECK(updated_at >= created_at)`；插入时等于 `created_at` | `updated_at` |

`ModelRecord.tags` 由 `model_tags` 与 `tags` 关联生成，按名称 BINARY 升序返回元组，无标签时返回 `()`。公共类型含 12 个字段，其中 11 个直映列，1 个来自关联查询。

### categories

| 字段 | SQLite 类型 | 默认值与约束 | 公共映射 |
| --- | --- | --- | --- |
| `id` | INTEGER | 主键，自动生成，`CHECK(id > 0)` | `Category.id` |
| `name` | TEXT | UNIQUE，按 BINARY 比较；非空白检查 | `Category.name` |

### tags

| 字段 | SQLite 类型 | 默认值与约束 |
| --- | --- | --- |
| `id` | INTEGER | 主键，自动生成，`CHECK(id > 0)`；仅后端使用 |
| `name` | TEXT | 全局 UNIQUE，按 BINARY 比较；非空白检查；公开接口返回名称 |

### model_tags

| 字段 | SQLite 类型 | 默认值与约束 |
| --- | --- | --- |
| `model_id` | INTEGER | 非空；外键到 `cad_models.id`，`ON DELETE CASCADE` |
| `tag_id` | INTEGER | 非空；外键到 `tags.id`，`ON DELETE CASCADE` |

复合主键 `PRIMARY KEY(model_id, tag_id)` 禁止重复关联。删除模型只清理其关联行，标签本身保留。删除标签清理该标签所有关联，模型保留。所有外键即时检查，主键更新使用默认 `NO ACTION`，接口不修改 ID。

### 共用 CHECK 与应用层校验

- 名称采用 `CHECK(length(trim(name)) > 0 AND instr(name, char(0)) = 0)`。Service 先用 Python `strip()` 处理 Unicode 空白，再拒绝空名和 NUL。数据库检查是最低保障。
- 非空路径列检查规定前缀，且前缀后有路径段。完整检查拒绝 NUL、冒号、反斜杠、尾随斜杠及任何空、`.` 或 `..` 路径段。可用 `instr` 与在值两端补斜杠后的子串检查表达，避免使用 SQLite 扩展。Storage 再校验 Windows 文件名限制及真实解析后的数据根边界，处理符号链接和联接点。外部 `source`、`png_path` 和导出目标不持久化。
- 时间统一为 `YYYY-MM-DDTHH:MM:SS.ffffffZ`。用按位限定 ASCII 数字和分隔符的 `GLOB` 做形状检查，Service 校验真实日历和 UTC。元数据更新取当前 UTC 与已有 `updated_at` 的较大值，避免系统时钟回拨造成排序倒退。

### SQLite Schema 1 完整 DDL

以下 SQL 可在空库直接执行。先在事务外启用外键，初始化器再以第 7 节的一次显式写事务执行建表、索引和版本写入，并在提交前检查外键。故意省略 `IF NOT EXISTS`，避免意外接受结构不一致的旧表；重复初始化由版本和结构校验分支处理。唯一约束和主键已生成对应的 SQLite 索引，不另建重复索引。`AUTOINCREMENT` 可能创建 SQLite 自管的 `sqlite_sequence`，不属于核心表。

```sql
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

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

PRAGMA application_id = 0x4341444C;
PRAGMA user_version = 1;
COMMIT;
```

## 3. ER 关系与索引

- `categories (0..1) ← cad_models (0..N)`。单个模型可无分类或属于一个分类，一个分类可关联零到多个模型。
- `cad_models (1) ← model_tags (N) → tags (1)`。每条关联恰好对应一个模型和一个标签，模型和标签各可有零到多条关联。

| 索引或约束 | 用途 |
| --- | --- |
| `UNIQUE(sha256)` | 点查、并发去重，供定向冲突处理使用。 |
| `UNIQUE(file_path)`、`UNIQUE(thumbnail_path)` | 防止不同模型登记相同受管文件，供一致性恢复查路径引用。 |
| `UNIQUE(categories.name)`、`UNIQUE(tags.name)` | 名称冲突判定、标签名称到 ID 的查找及列表排序。 |
| `cad_models(updated_at DESC, id DESC)` | 默认排序和同一时间戳的稳定顺序。 |
| `cad_models(category_id, updated_at DESC, id DESC)` | 分类筛选与排序，也用于分类外键动作定位引用行。 |
| `cad_models(format, updated_at DESC, id DESC)` | 支持按格式过滤后排序。格式取值少，后续以执行计划和数据量验证收益。 |
| `model_tags` 主键索引 `(model_id, tag_id)` | 模型标签回填、替换、模型侧级联和关联去重。 |
| `model_tags(tag_id, model_id)` | 标签反查、全标签匹配和标签侧级联。 |

首版实现子串匹配可扫描候选模型，普通 B-tree 对任意子串无直接帮助。用实际执行计划评估索引，当前不预设全文检索或全字段组合索引。

## 4. 查询与映射

- `ModelMetadata` 用于更新模型的名称、描述、分类及完整标签集合。标签归一后先解析为 ID，再替换关联。空标签集合表示清空该模型的关联。
- `SearchQuery` 中空关键词、空标签元组及两个可选字段的 `None` 都表示省略相应条件；`category_id=None` 无法表达仅查未分类。合法但不存在的分类 ID 或标签名返回空列表。
- 推荐用在每个连接注册的内部 Python `casefold()` 函数配合 SQLite `instr`，实现名称或描述的大小写不敏感字面子串匹配。`%`、`_` 等为普通字符。参数绑定，避免词法注入和隐式通配。标签名称归一规则与关键词匹配独立。
- 关键词的名称或描述条件内部用 OR，再与分类、格式、标签条件用 AND。标签先按归一后的名称去重；用分组计数或逐项存在判定实现全部命中，模型可以拥有额外标签。缺少任一请求标签则该模型不命中。以模型为主结果，每个 ID 只出现一次，按 `updated_at DESC, id DESC` 排序。
- 在同一读快照批量读取入选模型的**所有**标签，避免只回填匹配用标签和 N+1。较大集合按 SQLite 参数预算分批读取；多标签谓词也须处理参数预算，例如按批次对匹配模型 ID 取交集并沿用原排序。列表顺序和标签元组顺序分别确定。

### 仅查询未分类模型

当前 `SearchQuery.category_id=None` 表示忽略分类条件，不能表达 `category_id IS NULL`。保持此语义和有效 ID 范围，不使用 0、负值或其他哨兵。

- **首版兼容方案**：UI 仅通过 `list_models(SearchQuery(..., category_id=None))` 应用关键词、格式和标签筛选，再从返回记录中保留 `record.category_id is None`。筛选保留原顺序，无需更改契约；代价是读取全部满足其他条件的记录。未来引入数据库分页时，需先下推过滤再分页。
- **待审批的公共扩展**：在 `SearchQuery` 末尾增加默认 `False` 的 `uncategorized_only: bool`，由 Repository 下推 `category_id IS NULL`。旧构造调用及 `None` 语义保持；该标志与具体分类 ID 同时出现时抛 `ValidationError`。这会改变 dataclass 字段列表、序列化及模拟服务行为，需总控、A、B 共同审核，并更新契约测试、所有调用方和文档。无需迁移四表 Schema。本轮不采用该字段。

## 5. 连接、外键与并发

- 每个工作单元新建并关闭一条本线程连接。在创建线程使用并关闭，保留 SQLite 的线程检查。Repository 共享同一工作单元连接，禁止跨线程、跨用例缓存。
- 连接进入事务前设置 `PRAGMA foreign_keys = ON`，读回确认值为 1，失败即关闭连接和报错。另配置有界忙等待并注册查询函数。Python 3.11 下推荐用 `isolation_level=None` 配合显式 BEGIN/COMMIT/ROLLBACK。
- 推荐本机数据目录启用 WAL，`synchronous=FULL`。初始化时在建表事务外确认日志模式，连接级设置按连接配置。如总控选择回滚日志模式，维持同样的 API，重新验证锁等待行为。V1 不面向共享网络文件系统。
- 默认推荐 `busy_timeout=3000ms` 并允许组装时调整。写使用 `BEGIN IMMEDIATE`，SQLite 同一时间只有一个写者。锁等待耗尽将 `SQLITE_BUSY`、`SQLITE_LOCKED` 及其扩展码映射为 `RepositoryError`。Repository 不自动重放写操作或带文件副作用的用例。
- CAD 解析、文件复制和哈希在事务外完成。写事务中仅保留必要数据库操作及发布已就绪文件所需的短操作。Service 在后台执行可能阻塞的用例。读快照短期开启，避免长期持有读连接。

### 首版并发支持范围

同一个模型库只允许**一个应用进程**打开，第二个进程连只读模式也拒绝。不同 worktree 或不同数据根可独立运行。应用在规范化数据根后，以 `database/library.lock` 上的 Windows OS 级排他文件锁取得库的所有权，先于初始化、恢复和打开业务连接；所有工作线程退出、连接关闭后才释放。按系统锁结果判定占用，锁文件存在不代表占用，运行时不得删除或替换锁文件。非协作工具直接打开在用 SQLite 文件、改动锁文件或共享网络根均超出支持范围。

| 范围 | v0.2 约定 |
| --- | --- |
| 多线程数据库访问 | 支持单进程内每个工作单元的独立连接与读快照，写事务由 SQLite 序列化，锁等待有界。连接与会话留在创建线程。 |
| 多线程文件操作 | 每库一个进程内互斥区，串行处理导入、删除、缩略图换版、补偿和回收。持锁先于打开写事务，禁止持 DB 事务反向等待文件锁。读路径仅表示当前快照，若 Windows 因预览持有文件句柄而拒绝回收，保留日志延期清理。 |
| 多进程数据库访问 | 应用第二实例在打开 DB 前拒绝；SQLite 自身的多进程锁能力不构成本项目支持。 |
| 多进程文件操作 | 同一库不支持。独占所有权覆盖操作日志、私有暂存与受管文件；SQLite 写锁只保护数据库。 |
| 日志并发保护 | 所有日志状态转换、恢复扫描和销毁在同一进程内互斥区完成。恢复在本库所有权下、开放业务前执行。异常无法判定时暂停该库后续文件写入，避免后续操作让恢复证据失去唯一性。 |

## 6. 事务与约束失败

- `Database.connect()` 创建只读工作单元，用显式读事务固定多次 SELECT 的一致视图。`Database.transaction()` 创建独立的写工作单元，退出时提交，异常则回滚。Repository 不提交、不单独开连接。工作单元离开作用域即失效。
- 模型写入、标签创建和关联替换共用一个写事务。写接口失败将会话标记为仅可回滚，防止调用者捕获异常后提交一半的更新。提交前取得的记录只在提交成功后交给 UI。
- 哈希预查仅用于早失败。插入使用定向 `ON CONFLICT(sha256) DO NOTHING`，按受影响行数区分新建和冲突；冲突时在同一写事务按哈希读取已存在的正整数 ID，抛 `DuplicateModelError(existing_id)`。查不到 ID 属于持久化异常。其他约束错误映射各自的错误类型，禁止用宽泛的忽略策略跳过约束。
- COMMIT 报错时若事务仍活动则回滚。若无法确认提交结果，Service 禁止直接重放或删除受管文件，关闭旧连接后按文件操作日志和已提交视图核对。连接清理失败应保留原始故障、记录次要诊断并关闭或作废会话。

## 7. 初始化与版本管理

1. 组装根解析数据根和数据库路径。启动时、后台任务开始前调用 `initialize()`，确保数据库父目录存在。同一路径的初始化不与应用用例并行，数据库锁用于防止并发初始化。
2. 创建连接、验证外键及运行库最低能力（SQLite 3.24 或更新版本，支持定向 UPSERT）。设置持久日志模式前先只读识别数据库，拒绝未知或不支持的库。确认后设置日志模式，再在写事务内重新读取 `PRAGMA user_version`，核对应用标识 `application_id`（建议项目专用常量 `0x4341444C`）和已知 schema 结构。
3. 仅将版本 0、应用标识 0 且无用户 schema 对象的数据库视为可初始化空库。在同一事务创建四张表、索引、设置应用标识和版本 1，并执行 `foreign_key_check`。存在未知用户对象、标识不一致或校验失败时停止，保留原库。
4. 已是受支持版本时校验必需结构和索引定义，无需重复创建；缺失、被改写或版本高于支持上限均抛 `RepositoryError`，不猜测修复。事务提交后才允许业务连接。打开已有库使用禁止隐式建库的模式并检查版本。
5. 未来升级前先以可恢复的 SQLite 备份保留原库，确认无其他应用访问。按版本顺序在一个显式事务中执行迁移、验证定义、数据及外键，再将 `user_version` 更新到目标版本。一旦失败，回滚结构、数据和版本；不静默降级。迁移需有真实旧版样本和恢复演练。V1 没有可认领的历史 schema。

## 8. 受管文件与数据库一致性

### 8.1 日志文件协议

Service 编排事务，Storage 管理文件操作、日志与恢复。每次操作使用应用生成的 UUID，日志为同一数据根下的 `staging/operations/<operation_id>.json`，操作私有暂存目录为 `staging/work/<operation_id>/`。每份日志是 UTF-8 JSON 单对象，格式版本 `version: 1`。至少包含 `operation_id`、`kind`（`import`、`delete`、`thumbnail`）、`state`、`model_id`（导入分配前为空）、`expected_before`、`expected_after`、`files` 和 UTC `updated_at`。前后镜像只含模型 ID、SHA-256、原文件路径和缩略图路径，缺失行用 JSON null；文件条目记录用途、数据根相对路径、暂存或回收目的路径以及可校验的大小和摘要。正在写入的私有暂存文件可暂缺摘要，发布前必须补齐。外部源文件路径和内容不写入日志，恢复也不接触外部源文件。

日志初建和每次状态更新先写同目录临时文件，刷盘后同卷原子替换目标日志；初建并成功发布日志后才允许创建私有暂存或改变受管文件。发布模型和缩略图采用同卷、禁止覆盖目标的原子改名；检测目标冲突即停止并保留证据。日志临时文件不能直接解释为状态；无法解析或版本未知的日志保留并报告。日志文件、暂存及回收均要求在同一受管卷，排除重解析点。首版目标是进程异常退出可恢复，断电及文件系统缓存持久性另行验证。

### 8.2 状态与进入条件

| 状态 | 进入条件及下一步 |
| --- | --- |
| `PREPARED` | 已原子落盘计划和暂存路径，尚未允许提交。导入及缩略图可以开始写私有暂存；删除在读得目标行后记录旧路径及预定回收路径。 |
| `READY` | 导入或缩略图已完成暂存、校验、摘要与文件刷盘；删除已确认事务内取得的原始行和待回收路径。尚未允许提交。 |
| `DB_PREPARED` | 同一写事务内已建立完整前后镜像和未提交数据库变更，日志成功持久化。导入和缩略图现在才可发布新文件；删除保持原文件不动。 |
| `COMMIT_PENDING` | 导入或缩略图已发布并核对新文件；删除已完成未提交的删行。此状态持久化成功后才允许发出 SQLite COMMIT。退出或丢失提交响应时，恢复必须通过新连接核对结果。 |
| `COMMITTED` | 正常路径收到提交成功，或恢复从持久化数据确认后镜像。允许回收无引用旧文件和暂存。 |
| `ROLLED_BACK` | 未进入允许提交的状态且旧事务已关闭，或确认回滚，或恢复核对仍为前镜像且无新路径引用。仅清理本操作的私有暂存和未引用新文件，保持旧文件。 |
| `DONE` | 所有应做的文件清理已经完成，需保留的文件检查通过。先保存 DONE，再删除日志。重启发现 DONE 只结束日志收尾。 |
| `NEEDS_REVIEW` | 查询失败、迹象矛盾、引用或文件身份不明、日志不可识别等使结果无法可靠判定。保留证据和文件，记录故障；可重试的 DB/锁失败恢复后重新核对，其他情形交人工处理。损坏到无法写回状态时保留原日志。 |

已确认提交但受 Windows 文件占用等影响无法清理，保留 `COMMITTED` 并可重试。已确认回滚但清理失败，保留 `ROLLED_BACK`。不得用清理失败改写已知数据库结果。

### 8.3 三类操作顺序与提交判定

| 操作 | 提交前顺序 | 提交结果核对与清理 |
| --- | --- | --- |
| 导入 | `PREPARED` → 复制源文件到私有暂存、校验并计算 SHA-256 → `READY` → 在写事务建立标签、模型和关联 → `DB_PREPARED` → 发布唯一模型路径 → `COMMIT_PENDING` → COMMIT。 | 新连接中模型 ID、SHA-256 和新模型路径均符合后镜像，且路径仅被目标记录引用，确认提交。新路径未被引用、对应导入记录未出现时确认回滚；已有模型的同一哈希位于别的路径时不删除已有文件。 |
| 删除 | 同一写事务读取原记录 → `PREPARED` → 核对旧文件与回收目的及登记镜像 → `READY` → 删除模型和关联 → `DB_PREPARED` → `COMMIT_PENDING` → COMMIT。原文件保持原位直到提交确认。 | 新连接找不到原模型 ID 且旧路径均无引用，可进入提交后回收。仍有与前镜像一致的模型行则判回滚，保持原文件。若模型行消失但任一路径仍被引用，保护文件并进入人工复核。 |
| 更新缩略图 | `PREPARED` → 复制和校验 PNG → `READY` → 在写事务补齐原记录镜像并登记唯一新路径 → `DB_PREPARED` → 发布新 PNG → `COMMIT_PENDING` → COMMIT。旧 PNG 保持原位。 | 新连接中同一模型身份的缩略图指向新路径，确认提交；仍等于前镜像且新路径无引用，确认回滚。两者都不是时保护新旧文件并复核。提交后只回收未被引用的旧路径；回滚只清理本次新增的暂存或无引用 PNG。 |

显式回滚必须确认事务已结束。COMMIT 抛错时，如果无法确认回滚，不推断结果。重新读取数据库前先结束原工作单元，不复用其读快照。已提交记录引用的文件若缺失，只能从本操作经验证的同身份暂存副本恢复；否则报告不一致，禁止通过删除记录或替换其他文件来掩盖故障。纯元数据和标签更新只使用数据库事务，无文件日志。

### 8.4 启动恢复与幂等性

1. 取得库的 OS 独占所有权，初始化或验证 Schema，并在开放业务前取得文件互斥区。检查日志文件名、版本、字段、路径归属和操作身份。未进入 `COMMIT_PENDING` 的日志没有提交资格。对 `COMMIT_PENDING` 及结果待确认的日志按新数据库快照核对。已可靠落盘的 `COMMITTED` 和 `ROLLED_BACK` 只需验证剩余清理资格，原行可能被后续已提交操作合法修改，无需重新匹配原镜像。若结果标记无法持久化，在问题解决前不开放后续文件写入。
2. 删除或移动文件前，在互斥区内使用新的读快照，同时检查所有 `cad_models.file_path` 和 `thumbnail_path` 引用，并校验目标是本操作授权的确切文件。使用受管规范路径，拒绝路径越界、重解析点及不明别名；若无法排除 NTFS 大小写、短文件名或硬链接别名，也不清理。该互斥区涵盖所有会新增或变更路径引用的应用操作，避免检查后路径又被引用。同一进程中其他仅修改元数据的事务不更改文件身份字段。
3. 对提交后的删除或旧缩略图，用日志预先记录的目的路径原子移动到本操作私有回收区，再删除。若原路径在而目标不在，核验后移动；若原路径不在而目标在，核验后继续回收；两者都不在可以视为已清理；两者都在、身份不匹配、引用不明或文件被占用时不覆盖、不猜测，保留日志。对确认回滚的新文件，按相同引用和身份规则清理。
4. 所有清理收尾后落盘 `DONE` 并删除日志。再次运行恢复时，仅处理尚存日志与仍存在的目标。已完成的移除不重复尝试，任何时候都不删除仍被数据库引用或来源不可核实的文件。不能得到可信数据库视图时，保留文件并报告，不开放新文件写入。

## 9. 错误规范与测试方案

- 缺失模型在 Service 的按 ID 入口表现为 `ModelNotFoundError`。重复哈希为 `DuplicateModelError(existing_id)`。用户输入和可预期分类、标签管理冲突为 `ValidationError`。文件及 CAD 失败分别为 `StorageError`、`CadParseError`。
- 约束意外失败、锁超时、只读工作单元写入、连接、版本及提交异常封装为 `RepositoryError`。保留异常链和非敏感诊断码，UI 消息不含 SQL 参数、绝对路径或原始驱动错误。具体方法的异常集合见 API 文档。

| 测试分组 | 验收点 |
| --- | --- |
| 初始化与版本 | 空库、重复初始化、同路多次启动、错误标识、新版本拒绝、迁移故障回滚、外键在每条连接启用。 |
| 表与映射 | 约束检查、可空分类与缩略图、字段和日期往返、标签稳定顺序、多 NULL 缩略图、路径拒绝。 |
| CRUD 和事务 | 模型增删改查、按 ID 缺失、分类改名与删除后的模型、标签全局唯一、显式删标签和删模型的不同级联结果、注入写失败后标签与模型整体回滚。 |
| 重复和并发 | 两个独立连接竞态插入同一 SHA-256、已有 ID 正确、非哈希约束未误判、锁超时及释放、读快照一致、只读会话拒绝写。 |
| 查询 | 各条件及全部组合、无匹配、重复请求标签、实际全标签回填、字面通配字符、Unicode casefold、等时间戳二级排序、大批标签参数预算。 |
| 一致性 | 在每个日志状态及文件移动后注入进程中断，覆盖提交结果未确认、删除延期、缩略图保旧、回收重试、被引用文件和 Windows 路径别名保护。验证第二实例在初始化前被拒绝，锁在退出后可重新取得。 |

Repository 和 Database 的实现测试将使用 `tests/unit/backend` 下的临时落盘库，验证跨连接和重启，避免触碰实际模型库。本轮已在指定 AgentLearning 解释器的 SQLite 3.53.4 内存库执行 DDL，检查四张表、四个显式索引、版本、代表性约束和外键删除行为。未运行 pytest；文件锁、文件日志恢复和故障注入仍须在实现后验证。

## 10. 总控待决规则

| 议题 | 候选方案 | 本稿推荐 |
| --- | --- | --- |
| 分类删除 | 拒绝删除仍在使用的分类；移入指定替代分类；解除分类 | `ON DELETE SET NULL`，保留模型，原分类失效。 |
| 标签显式删除 | 拒绝删除仍在使用的标签；解除关联后删除 | `ON DELETE CASCADE` 仅删除关联，标签本身由显式操作删除。模型删除始终保留标签。 |
| 名称唯一性与列表 | 大小写敏感；Unicode casefold 归一唯一。标签列表可仅列使用中的标签或列全部标签 | `strip()` 后按 BINARY 唯一和排序，大小写不同视为不同名称；标签列表含未使用标签；重名拒绝。更改唯一策略前需确认重名数据迁移。 |
| 关键词与时间戳 | SQLite 基础折叠或 Python Unicode casefold；缩略图和分类/标签维护是否推进模型时间 | 字面子串使用 Unicode casefold；仅模型元数据编辑推进 `updated_at`，缩略图和分类/标签管理不改变模型排序时间。 |
| 缩略图路径策略 | 固定路径加备份；唯一版本路径加提交后回收 | 唯一版本路径，首版只登记，无清空接口。 |
| SQLite 日志模式与持久性 | WAL 或回滚日志；进程异常恢复之外另验断电持久性 | 本机 WAL、有界忙等待、按 v0.2 的单进程所有权和恢复规约验证；备份工具与断电持久性另行验收。 |
| 前端管理入口 | 后端内部先具备生命周期操作；扩展公开端口 | 本轮只定义后端接口，前端继续使用现有公开端口。扩展须经总控、A、B 审核。 |

与四个公共 dataclass 和两个 Protocol 无签名冲突。当前 `ARCHITECTURE.md` 的“同哈希初版拒绝重复导入并返回已有记录”与 `INTERFACES.md` 的异常口径不一致。按总控决定，所有导入路径统一抛 `DuplicateModelError(existing_id)`。建议由总控安排共享文档负责人将架构文字改为“同哈希拒绝导入并抛出 `DuplicateModelError(existing_id)`；调用方可按该 ID 查询已有记录”。同步确认架构与接口示例不再暗示直接返回旧记录。本轮不修改这两份基线。
