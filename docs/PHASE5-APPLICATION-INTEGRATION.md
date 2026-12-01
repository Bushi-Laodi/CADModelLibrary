# Phase 5-03 应用组装方案设计与接口核查

状态：待项目总控审核。本文件区分当前实现、拟议组装方式和后续验收项。

## 1. 核查基线与当前实现

- 工作区 `D:\SchoolWork\project\CADModelLibrary-Integration`，分支 `integration/phase5`，HEAD `ad65f30`。已核验 `25663a6`（后端）和 `dd709cf`（前端）均为 HEAD 的祖先。
- Phase 5-02 基线为总控提供的 `93 passed, 1 warning`。本轮只做静态核查，未重跑测试、启动 GUI 或初始化数据库。当前 `tests/integration/` 在 Git 中只有 `.gitkeep`，不能将基线结果当作整窗启动、退出或端到端工作流已验收的依据。

| 路径 | 当前职责与实现状态 |
| --- | --- |
| [main.py](../main.py) | 已实现源码入口：按自身路径把 `src` 加入 `sys.path`，调用无参 `cad_library.app.main()`，通过 `SystemExit` 返回退出码。 |
| [app.py](../src/cad_library/app.py) | 组装根占位：`main() -> int` 仅打印 P2 骨架提示并返回 0。没有创建 QApplication、配置、数据库、服务或窗口。 |
| [config.py](../src/cad_library/config.py) | 已实现冻结的 `LibraryConfig`，包含规范化后的 `data_root`、工厂 `for_workspace()` 和 `staging_dir` 属性。 |
| [contracts.py](../src/cad_library/contracts.py)、[exceptions.py](../src/cad_library/exceptions.py) | 已定义两个 Protocol、四个冻结 dataclass、`ModelFormat` 和领域异常。Qt、OCP、VTK 类型未进入共享契约。 |
| [repositories/](../src/cad_library/repositories/) | 已实现 Database、Session、三个 Repository 与 Schema 1 SQL，处理连接、事务、查询及记录映射。 |
| [services/](../src/cad_library/services/)、[core/storage/](../src/cad_library/core/storage/) | 已实现 ModelService 和 FileStorage。覆盖模型 CRUD、条件检索、SHA-256 去重、导入、导出及缩略图登记；元数据和受管文件保留现有失败补偿。 |
| [core/cad/](../src/cad_library/core/cad/) | 已实现 STEP/STP、STL 分派，源文件预检，STEP 经 OCP 网格化和 VTK 转换，STL 解析，以及统一 CadLoader。 |
| [core/rendering/](../src/cad_library/core/rendering/) | 已实现 ModelScene、VTK 初始化和离屏 ThumbnailRenderer。 |
| [ui/](../src/cad_library/ui/) | ModelPreviewWidget、ThumbnailWorkflow 已实现。`ui/main_window.py` 与 `ui/dialogs/` 尚无可用主窗口或业务对话框，分类、列表、工具栏未组装。 |
| [logger.py](../src/cad_library/logger.py)、[resources/](../resources/) | logger 组装模块为占位，现有实现各自使用标准 logging。资源目录位于仓库根，Git 中只有 `icons/` 和 `styles/` 下的占位文件。首版可使用标准 Qt 样式。 |

## 2. 模块依赖关系

下图的 App 和 MainWindow 连线表示待实现的组装；其余为当前代码中的调用或注入关系。

```mermaid
flowchart LR
    Entry["main.py"] --> App["app.py 组装根"]
    App --> Window["MainWindow"]
    Window --> Port["ModelServicePort"]
    Port -. 实现 .-> Service["ModelService"]
    Service --> DB["Database / Session"]
    DB --> Repo["三个 Repository / SQLite"]
    Service --> Storage["FileStorage"]
    Service --> CadPort["CadLoaderPort.validate"]
    CadPort -. 实现 .-> Loader["CadLoader"]
    Window --> Preview["ModelPreviewWidget"]
    Window --> Flow["ThumbnailWorkflow"]
    Flow --> Port
    Flow --> Renderer["ThumbnailRenderer"]
    Preview --> Loader
    Flow --> Loader
    Renderer --> Loader
    Preview --> Scene["ModelScene / VTK"]
    Renderer --> Scene
```

UI 只依赖服务端口和公共数据类型。具体 CadLoader 同时注入 A 的服务和 B 的组件：A 通过 `CadLoaderPort.validate()` 使用它，B 的预览、缩略图解析通过具体类的 `load_polydata()` 使用它。只有组装根、B 的 CAD 与 UI 代码需要了解该具体实现。

## 3. 真实接口与行为

签名省略 `self`。上下文管理器的 `Iterator[Session]` 是源码标注，调用方式是 `with database.connect() as session` 或 `with database.transaction() as session`。

### 3.1 Database、ModelService 与公共契约

| 类或成员 | 源码签名 | 使用方式 |
| --- | --- | --- |
| `LibraryConfig` | `LibraryConfig(data_root: Path)`；`for_workspace(workspace_root: Path) -> LibraryConfig`；`staging_dir: Path`（属性） | 组装根一次创建。工厂取工作区下的 `data`，构造时解析为绝对路径。 |
| `Database` | `Database(data_root: Path, *, busy_timeout_ms: int = 3000)`；`initialize() -> None` | 构造只保存位置和超时。初始化创建数据库目录、空库建表及索引，已有库校验应用标识、版本、预期结构名称及外键。失败报告 `RepositoryError`。 |
| `Database` | `connect() -> Iterator[Session]`；`transaction() -> Iterator[Session]` | 各工作单元新建一个当前线程的 SQLite 连接，并启用外键。读取开启只读事务，写入使用 `BEGIN IMMEDIATE`。各自退出后关闭连接，写入成功提交，失败回滚。 |
| `Session` | `Session(connection: sqlite3.Connection, *, writable: bool)` | Database 内部创建。每个 Session 创建绑定自身的 `ModelRepository`、`CategoryRepository`、`TagRepository`，通过 `models/categories/tags` 访问。组装根、UI、调用者不用单独构造 Repository。 |
| `ModelService` | `ModelService(config: LibraryConfig, database: Database, cad_loader: CadLoaderPort)` | 配置与 Database 的数据根必须相同，否则抛 `ValueError`。服务自己创建 FileStorage 和文件操作锁，方法内部按需打开读写工作单元，实例不持有长连接。 |

数据库和服务均无 `close()`。一个应用进程对同一模型库共享一个 ModelService。在业务任务结束后释放对象引用即可；仍在运行的任务必须先退出其工作单元。

`contracts.py` 定义冻结的 `ModelRecord`、`Category`、`ModelMetadata`、`SearchQuery`，以及 `ModelFormat = Literal['step', 'stl']`。`ModelRecord` 中的文件和缩略图路径是相对数据根的存储路径，UI 通过服务获得绝对路径。

| `ModelServicePort` 现有方法 | 组装中的用途 |
| --- | --- |
| `list_models(query: SearchQuery = SearchQuery()) -> list[ModelRecord]`、`get_model(model_id: int) -> ModelRecord` | 列表筛选、刷新指定模型。 |
| `import_model(source: Path, metadata: ModelMetadata) -> ModelRecord`、`update_model(model_id: int, metadata: ModelMetadata) -> ModelRecord`、`delete_model(model_id: int) -> None` | 导入、编辑、删除。重复导入抛 `DuplicateModelError(existing_id)`；不存在的 ID 抛 `ModelNotFoundError`。 |
| `resolve_model_path(model_id: int) -> Path`、`resolve_thumbnail_path(model_id: int) -> Path \| None` | 解析真实受管文件。未登记缩略图时返回 None；已登记但文件丢失时是存储错误，UI 显示占位。 |
| `set_thumbnail(model_id: int, png_path: Path) -> ModelRecord`、`export_model(model_id: int, destination: Path) -> Path` | 前者复制临时 PNG 并登记新路径，提交后回收旧图；后者将副本写到指定文件且拒绝覆盖。 |
| `list_categories() -> list[Category]`、`create_category(name: str) -> Category`、`list_tags() -> list[str]` | 分类导航、分类创建、标签筛选。首版 UI 不绕过端口调用 Repository 的分类或标签维护方法。 |

统一在 UI 业务任务边界处理 `CadLibraryError`。保留 `ValidationError`、`CadParseError`、`StorageError`、`RepositoryError` 等区分，日志保留诊断信息，界面只展示可理解且无敏感路径的提示。重复导入可凭 `existing_id` 选中已有模型。

### 3.2 CAD Loader 与渲染器

| 对象 | 真实签名 | 行为 |
| --- | --- | --- |
| `CadLoader` | `CadLoader(mesh_params: MeshParameters \| None = None)` | 不传参数时创建默认 MeshParameters。实例保存不可变参数，可共用。 |
| `CadLoaderPort`、`CadLoader` | `validate(source: Path) -> None` | ModelService 导入时传入保留规范扩展名的暂存副本。校验执行完整加载和网格化，成功返回 None，不把 VTK 数据返回给后端。 |
| `CadLoader` | `load_polydata(source: Path) -> vtkPolyData` | 扩展名小写归一，STEP/STP → step，STL → stl。STEP 以 OCP 读取并转换，STL 预检 ASCII/二进制再读取。调用者拿到独立网格数据。 |
| `ThumbnailRenderer` | `ThumbnailRenderer(loader: CadLoader, options: ThumbnailOptions = ThumbnailOptions())`；`render_polydata(polydata: vtkPolyData, output: Path) -> Path`；`generate_thumbnail(source: Path, output: Path) -> Path` | 默认 256×256，离屏渲染在 GUI 线程；Workflow 在 worker 解析后调用 `render_polydata`，无需在 GUI 线程再走 `generate_thumbnail` 的解析流程。 |

路径参数类型错误为 `TypeError`。不支持扩展名、不可读、空文件等预检错误为 `ValidationError`；解析、网格化或无有效几何为 `CadParseError`。渲染失败可抛 B 内部的 `ThumbnailRenderError`，Workflow 转成失败信号，导入记录不回滚。[格式识别](../src/cad_library/core/cad/formats.py) · [源文件预检](../src/cad_library/core/cad/file_checks.py) · [CadLoader](../src/cad_library/core/cad/loader.py) · [ThumbnailRenderer](../src/cad_library/core/rendering/thumbnail.py)

### 3.3 预览与缩略图工作流

| 对象 | 真实签名或信号 | 行为 |
| --- | --- | --- |
| `ModelPreviewWidget` | `ModelPreviewWidget(loader: CadLoader, parent: QWidget \| None = None, style: SceneStyle = SceneStyle())` | GUI 线程构造。内部创建 ModelScene、QVTK 交互器及专用线程池。 |
| `ModelPreviewWidget` | `load_model(source: Path) -> None`；`set_polydata(polydata: vtkPolyData) -> None` | 前者递交后台加载，后者在 GUI 线程直接展示内存网格并使旧加载结果过期。主窗常规选择走前者。 |
| `ModelPreviewWidget` | `clear() -> None`；`reset_camera() -> None`；`shutdown(timeout_ms: int = 3000) -> None` | 清空按请求序号使旧结果过期，不强行中止正在解析的线程；可重置相机。关闭在 GUI 线程断开桥接信号，等待线程池，移除 renderer 并 Finalize 交互器。 |
| 预览信号 | `load_finished(Path)`、`load_failed(Path, str)`、`status_changed(str)` | 用于状态栏、加载和错误反馈；窗口自己的路径解析也需使用选择序号或模型 ID 过滤迟到结果。 |
| `ThumbnailWorkflow` | `ThumbnailWorkflow(service: ModelServicePort, renderer: ThumbnailRenderer, loader: CadLoader, staging_dir: Path, *, service_thread_safe: bool = True, parent: QObject \| None = None)` | 传同一服务、同一 loader、渲染器和 `config.staging_dir`。构造时生成会话名，临时目录在实际渲染时创建。 |
| `ThumbnailWorkflow` | `request(model_id: int, *, force: bool = False) -> None`；`cancel(model_id: int) -> bool` | GUI 提交。按模型 ID 去重，`force=True` 可在当前任务完成后安排重跑。取消设置事件并丢弃待重跑请求。 |
| `ThumbnailWorkflow` | `shutdown(timeout_ms: int = 5000) -> None`；`cleanup_stale_temp_dirs() -> int` | 关闭取消任务、断开信号并等待；等待完成才清理本会话目录，超时保留。跨会话清理另有独占锁前置条件。 |
| 工作流信号 | `finished(int)`、`failed(int, str)`、`cancelled(int)` | GUI 按模型 ID 局部刷新。成功后重新解析缩略图路径；失败保留已有图或显示占位。 |

`resolve_model_path()` 和 `set_thumbnail()` 是 **ModelServicePort** 的方法，不是 Workflow 的公开方法。默认安全模式下，加载 worker 先调用前者再解析网格；GUI 消费网格并写临时 PNG；登记 worker 调用后者并在 `finally` 删除临时 PNG。若 `service_thread_safe=False`，解析路径和登记都改为 GUI 执行，CAD 解析仍在 worker。本轮方案对真实 ModelService 使用 True。[预览实现](../src/cad_library/ui/widgets/model_preview.py) · [缩略图工作流实现](../src/cad_library/ui/thumbnail_workflow.py)

## 4. 对象创建与统一目录

`app.py` 是唯一组装根。先创建配置和数据库，再创建一个 CadLoader，以便将其注入 ModelService。对于 Qt 对象，先有 QApplication，再构造窗口及组件。

```mermaid
flowchart TD
    App["app.py：GUI 主线程"] --> Qt["QApplication"]
    App --> Cfg["LibraryConfig.for_workspace"]
    Cfg --> Db["Database / initialize"]
    App --> Loader["一个 CadLoader"]
    Cfg --> Service["一个 ModelService"]
    Db --> Service
    Loader --> Service
    Loader --> Renderer["ThumbnailRenderer"]
    Qt --> Preview["ModelPreviewWidget"]
    Loader --> Preview
    Qt --> Workflow["ThumbnailWorkflow"]
    Renderer --> Workflow
    Loader --> Workflow
    Service --> Workflow
    Cfg -- staging_dir Path --> Workflow
    Preview --> Window["MainWindow 接管两个组件"]
    Workflow --> Window
    Service -- ModelServicePort --> Window
```

组装根从源码位置确定工作区根；当前源码布局下 `app.py` 可用 `Path(__file__).resolve().parents[2]`，避免依赖启动时的当前目录。A、B 使用同一份配置。需要测试隔离时，由测试把临时数据根注入 `LibraryConfig(data_root=...)`。

| 位置（相对 worktree 或数据根） | 当前创建时机 | 注入责任 |
| --- | --- | --- |
| worktree 的 `data/`、其下 `database/library.sqlite3` | `LibraryConfig` 本身不建目录。`Database.initialize()` 创建数据库父目录并建库或验证已有库。 | A 在 `app.py` 将 `config.data_root` 传给 Database 与服务装配。 |
| `data/models/`、`data/thumbnails/` | FileStorage 发布受管模型或缩略图时按需创建父目录。 | ModelService 内部按同一 config 构造 FileStorage。UI 不直接写入。 |
| `data/staging/work/op-*/` | FileStorage 复制外部输入时按需创建。`stage_copy()` 退出时清理私有目录。 | A 维护；B 不扫描或删除。 |
| `data/staging/thumbnails-tmp/<session_id>/` | Workflow 在渲染前按需创建；登记任务清理 PNG，工作流安全关闭时清理自己的会话目录。 | A 将 `config.staging_dir` 的 Path 传给 Workflow；B 只管理其会话子目录。 |
| worktree 的 `resources/icons/`、`resources/styles/` | 源码资源目录，随检出提供占位。应用不创建运行时副本，也不从 `data/` 查找资源。 | 将来确有资源时，A 由同一工作区根解析路径，B 负责文件和 UI 使用；首版可不新增配置字段。 |

## 5. MainWindow 布局与交互

B 拟在 `ui/main_window.py` 实现 `MainWindow(service, preview, thumbnail_workflow)`，这不是已存在接口。参数分别采用 `ModelServicePort`、`ModelPreviewWidget`、`ThumbnailWorkflow`。A 在 `app.py` 创建组件时可先用默认 parent，随后由 MainWindow 通过中央分栏布局接管 preview，给 workflow 设置 Qt 父对象。窗口持有实例并负责 UI 信号连接与关闭。仓库里已有 preview 内部 QVTK 交互器，MainWindow 无需再创建一套。

| 区域 | 首版内容 |
| --- | --- |
| 顶部 | 导入、编辑、删除、导出、刷新、搜索和重置视角。搜索主要用关键词、当前分类，可提供格式及标签筛选。 |
| 左侧 | “全部模型”和实际分类。先复用 `list_categories()`。若需“未分类”，当前接口只能从 `category_id=None` 的查询结果中过滤 `record.category_id is None`，不能将查询字段的 None 改成“未分类”语义。 |
| 中间 | 简洁模型列表。展示名称、格式、格式化大小和缩略图，占位图处理未登记或文件缺失。用稳定的 `record.id` 作为行及回调标识。 |
| 右侧 | 直接嵌入 ModelPreviewWidget。选择变化后通过服务取得库内绝对路径，在 GUI 线程调用 `load_model`；取消选择时 `clear()`。 |
| 状态与反馈 | 状态栏显示负载、路径解析、导入及缩略图状态。按钮按任务期间的可用状态启停，错误提示由 GUI 线程显示。 |

导入成功后先更新列表，再调用 `request(record.id)`；缩略图失败不回滚导入。关闭或者删除某模型前取消其缩略图任务并丢弃该 ID 的迟到结果。删除成功后刷新列表并清理对应预览；导出通过服务拒绝覆盖同名目标。编辑或刷新尽量保留仍存在的选中 ID。首版不引入额外业务端口、导航框架或数据库视图。

## 6. 启动流程

```mermaid
flowchart TD
    Entry["main.py 定位 src 并调用 app.main"] --> Qt["主线程创建 QApplication"]
    Qt --> Config["解析 worktree 根并创建 LibraryConfig"]
    Config --> Db["创建 Database 并 initialize"]
    Db --> OK{"初始化成功"}
    OK -- 否 --> Stop["报告启动错误并返回非零"]
    OK -- 是 --> Loader["创建共享 CadLoader"]
    Loader --> Service["创建共享 ModelService"]
    Service --> Components["创建 ThumbnailRenderer、预览及缩略图工作流"]
    Components --> Window["创建 MainWindow 并连接信号"]
    Window --> EventLoop["show 并进入 QApplication.exec"]
    EventLoop --> Exit["关闭流程结束后将退出码交回 main.py"]
```

保留 `main.py` 的无参转发方式。`QApplication` 建议只在实际入口调用时创建，测试可注入现有实例或独立装配对象。主窗显示后发起初次列表和分类异步加载。真实工作区暂存清理不能作为启动默认动作，详见第 12 节。当前 [run-python.cmd](../run-python.cmd) 走 `tests/manual/test.py`，后续桌面验收应明确从指定 AgentLearning 解释器运行 `main.py`；共享脚本是否改为正式入口由总控安排。

## 7. 退出流程

1. **GUI 线程关闭入口**：MainWindow 的关闭处理设置 closing 标志，禁用导入、删除、预览和缩略图请求，停止队列追加，断开或忽略行刷新回调。已有预览结果按序号丢弃，已有缩略图可协作取消。
2. **等待窗口拥有的业务任务**：未启动的任务可以不再执行；已经进入数据库或文件写入的任务应完成提交或回滚。可暂缓接受关闭事件，用 GUI 信号等待业务任务归零，避免阻塞 Qt 事件循环或强停线程。
3. **关闭 Workflow**：在 GUI 线程调用 `shutdown(timeout_ms=5000)`。它设置退出和取消事件，断开信号并等待自有线程池，等待成功才删除当前会话目录。超时只记录警告并保留该目录，不由窗口强删。
4. **关闭预览**：在 GUI 线程调用 `shutdown(timeout_ms=3000)`。它阻止新加载、断开回调、等待内部池，再清空场景、移除 renderer 并对交互器执行 `Finalize()`。离屏渲染的临时窗口由 ThumbnailRenderer 在自己的 `finally` 中释放。
5. **退出应用**：在窗口及组件仍有效时完成上述关闭，最后退出 Qt 事件循环。数据库连接在各自工作单元中关闭，不需要调用一个不存在的 `Database.close()`。退出或构造失败若已创建部分窗口组件，应在 GUI 线程按已创建对象回收。

两个组件的 `shutdown()` 都幂等，返回 None，且超时不等于线程已退出。验收时若暴露忙时退出或 Qt 销毁阶段仍等待的问题，优先由 B 提供 UI 内部可观察的任务收尾机制，等待完结后再销毁对象。避免依赖组件私有线程池字段或改变共享协议。

## 8. 线程分工与安全性

```mermaid
flowchart LR
    subgraph GUI["GUI 主线程"]
        Action["输入、选择和工作流状态"]
        Preview["预览场景 / VTK 交互器"]
        Render["离屏 VTK 渲染并写临时 PNG"]
        Refresh["刷新模型列表和缩略图"]
    end
    subgraph Worker["后台线程：各组件自己的任务"]
        Svc["业务查询与写入"]
        Parse["解析 CAD / 生成独立 vtkPolyData"]
        Register["set_thumbnail / 清理临时 PNG"]
    end
    Action --> Svc
    Action --> Parse
    Svc -- Qt 排队信号 --> Refresh
    Parse -- 预览结果 --> Preview
    Parse -- 缩略图网格 --> Render
    Render --> Register
    Register -- Qt 排队信号 --> Refresh
```

| 操作 | 线程与依据 |
| --- | --- |
| Qt 控件、事件、渲染窗口、场景和界面刷新 | GUI 主线程。预览和缩略图的内部信号使用排队连接，worker 不操作 QWidget。 |
| 数据库查询 | 初始化只在启动执行一次；常规列表、分类、路径查询建议由窗口业务 worker 执行，Workflow 在 True 模式下也在加载 worker 解析路径。每次调用使用当前线程的独立连接。 |
| 数据库写入及文件复制 | 导入、编辑、删除、导出在后台调用服务。写连接使用 `BEGIN IMMEDIATE`。受管文件相关的导入、删除、导出、缩略图登记使用同一 Service 的实例锁；锁不保证不同实例或进程之间互斥。 |
| CAD 解析 | 导入由业务 worker 调用 `CadLoader.validate`；预览与缩略图由各自专用池调 `load_polydata`，池上限各为 2。STEP 的读取、传输和提取 shape 受模块锁保护，不能据此认为所有网格化和渲染都受此锁保护。 |
| VTK 离屏渲染及缩略图登记 | GUI 线程构造离屏窗口、消费独立网格并产生 PNG；后续由 Workflow 的登记 worker 调 `set_thumbnail`。worker 将网格交付后不与 GUI 同时访问。同一 UI 线程的离屏渲染仍可能短暂占用事件循环，待演示验收。 |

**实际兼容性**：真实 ModelService 不缓存连接或 Session，只在调用内部使用；共享对象依赖固定配置、无状态 CadLoader 与实例级文件锁。Workflow 的默认 True 模式会跨不同 worker 调用服务的两个独立方法，而不共享数据库会话，因此与当前实现相容。路径解析成功和随后打开 CAD 文件之间仍有竞态，若其间删除了模型，预览或 Workflow 应进入正常失败分支。协作取消也不能回滚已开始的 `set_thumbnail()`。该结论只针对单进程、单数据根的共享服务模式。

## 9. AI A / AI B 文件修改边界

| 负责人 | 后续文件与任务 |
| --- | --- |
| AI A | 经总控指定，由 A 独占 `src/cad_library/app.py`：应用启动与生命周期、统一配置、Database 初始化、ModelService 和 CadLoader 实例注入、创建并最终组装 MainWindow。A 负责 `config.py`、`repositories/`、`services/`、`core/storage/` 和 `tests/unit/backend/` 中必要的后端修复与测试。 |
| AI B | 独占 `src/cad_library/ui/main_window.py` 和其他 `ui/` 实现，负责分类列表、模型列表、搜索、交互、异步业务调用、预览及缩略图接入与窗口关闭。B 负责 `core/cad/`、`core/rendering/`、`resources/` 和 `tests/unit/frontend/` 中必要的修复与测试。 |
| 共享范围 | `app.py` 不由 B 同时编辑，`ui/main_window.py` 不由 A 重写；双方按本文件约定注入参数。若需改 `main.py`、`run-python.cmd`、`tests/integration/` 或公共文档，先由总控指定单一负责人。当前不需要修改 `contracts.py`、`exceptions.py`、依赖声明。 |

## 10. 后续开发顺序

1. 总控审核窗口的注入签名、单数据根、关闭与验收口径，指定共享组装文件负责人。
2. B 实现受注入的最小 MainWindow，以模拟服务或测试夹具验证三栏布局、按钮、异步刷新和关闭。A 核对组装清单，可准备配置和数据库启动部分；接入窗口以 B 的构造签名落地为前置条件。
3. 由 A 在 `app.py` 接通真实 Database、ModelService、CadLoader 和现有预览、缩略图组件，使用独立测试数据根完成启动冒烟。
4. 双方按第 11 节联调，先通过列表、导入、选择预览和关闭，再验收缩略图、编辑、删除、导出及重启。缺陷由所属负责人修复，公共契约问题先交总控。

## 11. 验收标准

- **启动与路径**：通过 AgentLearning 的指定解释器运行 `main.py`，新建隔离数据根时成功显示主窗和空列表；换一个启动目录仍使用同一个配置数据根。数据库异常能提示并退出。测试不触碰实际模型库。
- **核心流程**：实际 STEP/STP、STL 能导入，列表显示名称、格式、大小等，模型副本与源文件一致；同内容重复导入可定位原 ID。关键词与分类筛选正确，编辑后列表刷新，导出拒绝覆盖，删除后保留导入源文件。
- **预览及缩略图**：快速连选时最终展示最后一次选择；可交互旋转及重置相机。离屏 PNG 可登记并出现在列表，失败时保留已有效的旧缩略图或显示占位，并保留已导入模型。
- **重启与异常**：重启仍可查询同一数据根内的模型、标签和缩略图。无效 CAD、文件缺失和无法写入时给出明确错误，不显示绝对路径或堆栈，不造成无提示冻结。
- **退出与并发**：空闲、预览解析中、缩略图生成或登记中、长导入进行中，都验证关闭策略。无关闭后的界面更新、跨线程 Qt 调用或 SQLite 连接异常。已开始的写操作完成提交或回滚；超时路径保留相关暂存文件。
- **测试交付**：补应用装配冒烟和代表性真实端到端测试，并复跑现有 93 项基线。真实 Windows 桌面下的应用启动、三维渲染和繁忙关闭另做人工验收，记录实际命令、通过项及未验证项。

## 12. 差异、待决事项与本轮状态

| 事项 | 实际情况及建议 |
| --- | --- |
| staging 接口与架构说明不一致 | `ARCHITECTURE.md` 写传入路径提供函数，实际 Workflow 构造接收 `staging_dir: Path`。组装直接传 `config.staging_dir`；由共享文档负责人后续同步架构。 |
| 应用入口和主窗缺失 | `app.main()`、`ui/main_window.py` 仍是占位，当前手工启动脚本也不启动正式应用。窗口建议签名须由 A、B 审核后落地。 |
| 跨会话暂存清理 | `cleanup_stale_temp_dirs()` 的源码说明要求持有单进程库锁，实际应用尚无进程锁。首版启动跳过该方法，保留正常会话内清理。要启用时先由总控决定库独占机制。 |
| 退出超时不可观测 | 两个组件的 `shutdown()` 都不返回是否已排空，Qt 对象销毁阶段的实际等待时间需要验收。优先通过 B 的 UI 内部生命周期接口解决，保持共享业务契约稳定。 |
| 仅筛选未分类 | `SearchQuery.category_id=None` 表示不按分类过滤。首版如需支持，可在返回结果上过滤；不在本阶段改公共签名。 |
| 现有异常语义有意保留 | 路径解析与删除可交错，取消不会撤销已提交的写入，异常退出后无完整全库恢复。UI 按模型 ID 丢弃迟到数据，后端继续使用现有异常与补偿。 |

本轮仅新增本文。核查采用 `git --no-optional-locks status`、`git rev-parse`、`git merge-base --is-ancestor`、`git ls-files`、`rg` 和 `Get-Content`。公共接口及业务代码均未修改，无提交、合并或推送。
