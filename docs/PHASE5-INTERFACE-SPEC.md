# Phase 5 接口冻结规格

版本：1.0 送审冻结稿。基线：`integration/phase5@ad65f30`。**总控批准后生效，批准前仅作为设计审阅依据。** 本文为 Phase 5 的接口主文档；[架构](PHASE5-ARCHITECTURE.md)、[任务书](PHASE5-DEVELOPMENT-PLAN.md)、[开发规范](PHASE5-CODING-STANDARDS.md) 和 [变更流程](PHASE5-INTERFACE-CHANGE-PROCESS.md) 引用本规格，不各自定义签名。原有 [INTERFACES.md](INTERFACES.md) 与 `contracts.py` 的公共业务契约原样保留。若与源码或旧文档出现冲突，走变更流程，不靠单方适配解决。

## 1. 核查范围与冻结分类

核查对象包括启动入口、配置、公共契约和异常、Database/Repository/Service、存储、CAD、渲染、两个 Qt 组件及后台、前台测试。当前 `app.main()` 只打印骨架提示，`ui/main_window.py` 只有模块说明。`tests/integration/` 只有占位文件。总控提供的 Phase 5-02 基线是 93 passed、1 warning，本轮未重跑。

| 类别 | 判定与冻结范围 |
| --- | --- |
| A：已有且稳定 | 四个冻结 dataclass、`ModelFormat`、两个 Protocol、既有领域异常、配置和 Database/Service/存储的现有用法；CadLoader、渲染器、预览和缩略图的现有构造、操作和结果信号。完整源码签名见第 7 节。 |
| B：已有但需调整接入 | `app.main() -> int` 保持签名，填入真正组装；现有两处组件 `shutdown(timeout_ms=...) -> None` 保留兼容行为，正式主窗口不以其同步等待作为繁忙关闭路径。Workflow 应接收实际的 `staging_dir: Path`，旧架构的路径提供函数口径待同步。`cleanup_stale_temp_dirs()` 需要库独占保证，首版不在启动时调用。 |
| C：尚未实现，批准后新增 | B 内部的 `MainWindow`，以及 Preview、Workflow 各自新增 `begin_shutdown() -> None` 和 `shutdown_finished = pyqtSignal()`。这三个新增契约不进入 `contracts.py` 或 `exceptions.py`。 |

边界：共享业务契约为 `contracts.py`、`exceptions.py`；A/B 组装契约为配置、服务、具体 CAD/渲染/Qt 组件及入口的约定；第 7 节其余签名是现有模块内的核查基线，并不把 Repository、SQLite 或几何内部实现开放给 UI。文件归属见任务书 §2，按接口冻结流程执行跨界变更。

## 2. 业务端口与数据语义（A 类）

`ModelRecord` 的 `file_path` 和非空 `thumbnail_path` 为数据根相对 POSIX 路径。UI 使用 ID 定位记录、通过服务取得绝对路径。分类名和标签名规则保持现状，模型名称去首尾空白后非空。时间为 UTC ISO 8601。方法省略 `self`，完整源码标注见第 7 节。下表异常为现有实现对正常业务故障的领域语义，编程错误不应伪装为业务成功。

| `ModelServicePort` 签名 | 成功结果与失败语义 | 应用调度 |
| --- | --- | --- |
| `import_model(source: Path, metadata: ModelMetadata) -> ModelRecord` | 返回已提交的新记录；重复哈希抛 `DuplicateModelError(existing_id)`，绝不返回旧记录。非法输入或分类为 `ValidationError`；解析、存储和数据库故障分别为 `CadParseError`、`StorageError`、`RepositoryError`。 | worker |
| `list_models(query: SearchQuery = SearchQuery()) -> list[ModelRecord]` | 名称或描述字面子串匹配、大小写归一，与分类、格式及全标签匹配做 AND。按更新时间、ID 降序。无命中返回空列表；非法条件、数据库故障分别为 `ValidationError`、`RepositoryError`。 | worker |
| `get_model(model_id: int) -> ModelRecord` | 返回记录；缺失抛 `ModelNotFoundError`，无效 ID 或数据库故障同上。 | worker |
| `update_model(model_id: int, metadata: ModelMetadata) -> ModelRecord` | 返回已提交的记录，元数据与标签关联原子替换；`ModelNotFoundError`、`ValidationError`、`RepositoryError`。 | worker |
| `delete_model(model_id: int) -> None` | 先删除库记录并提交，再清理库内副本。缺失或非法 ID、数据库故障同上；提交后清理失败记录警告，原始导入文件保留。 | worker |
| `export_model(model_id: int, destination: Path) -> Path` | 复制到完整文件路径，返回目标绝对路径。缺失、无效 ID、数据库故障同上，目标已存在或 I/O 失败为 `StorageError`。 | worker |
| `list_categories() -> list[Category]`、`list_tags() -> list[str]` | 返回分类、标签列表，可为空。数据库故障为 `RepositoryError`。 | worker |
| `create_category(name: str) -> Category` | 返回已提交分类；重名或非法名称为 `ValidationError`，库错误为 `RepositoryError`。 | worker |
| `resolve_model_path(model_id: int) -> Path` | 返回可用库内绝对路径；缺失模型、非法 ID、数据库故障同上，模型文件缺失或路径不安全为 `StorageError`。 | worker |
| `resolve_thumbnail_path(model_id: int) -> Path \| None` | 未登记返回 None；已登记但缺文件或路径不安全为 `StorageError`；缺失模型、非法 ID、数据库故障同上。 | worker |
| `set_thumbnail(model_id: int, png_path: Path) -> ModelRecord` | 复制有效 PNG、发布新路径、提交后才回收旧图。无效 PNG 或 ID 为 `ValidationError`，缺失模型为 `ModelNotFoundError`，另外可能有 `StorageError`、`RepositoryError`。 | Workflow 登记 worker |

UI 只持有 `ModelServicePort`。默认 `SearchQuery.category_id=None` 是不按分类过滤；“仅未分类”若需要，先在已查询结果中按 `record.category_id is None` 过滤。不得通过哨兵改变公开语义。

## 3. CAD、渲染和预览（A 类）

- **CAD**：`CadLoader(mesh_params: MeshParameters | None = None)` 持有冻结配置，组装根向服务注入其 `CadLoaderPort.validate(source: Path) -> None`。服务传规范扩展名的暂存副本。B 内部使用 `load_polydata(source: Path) -> vtkPolyData`，不加入业务契约。`.step/.stp` 归一为 step，`.stl` 为 stl，大小写不敏感。源文件须存在、为可读的非空普通文件，扩展名与预期一致；错误类型为 `TypeError`（参数非 Path）、`ValidationError`（文件级预检）、`CadParseError`（解析、网格化或无有效网格）。同一 loader 可被独立 worker 使用。STEP 模块锁保护读取、传输和取 shape；后续网格化对各自的 shape 操作。同一可变 VTK 对象不由两个线程同时访问。
- **渲染**：冻结的 `SceneStyle` 与 `ThumbnailOptions` 仅保存参数，无窗口资源；默认缩略图 256×256 RGB。`ModelScene(style: SceneStyle = SceneStyle())` 管理 renderer 和 actor 链，提供只读 `renderer/style`、`has_model()`、`set_polydata(polydata)`、`clear()`、`reset_camera()`。由预览和离屏渲染器各自创建，场景不拥有渲染窗口。`ThumbnailRenderer(loader: CadLoader, options: ThumbnailOptions = ThumbnailOptions())` 提供 `render_polydata(polydata: vtkPolyData, output: Path) -> Path` 和 `generate_thumbnail(source: Path, output: Path) -> Path`。前者接受 worker 产出的网格，要求目标为所在目录已存在的 PNG 路径，使用同目录临时文件发布输出，异常时清理临时文件，在 finally 释放场景和离屏窗口。后者会同步解析，业务 Workflow 不用它阻塞解析。场景、渲染窗口和渲染方法在 GUI 线程使用。渲染故障为内部 `ThumbnailRenderError(CadLibraryError)`，由 Workflow 转成失败信号。
- **预览**：`ModelPreviewWidget(loader: CadLoader, parent: QWidget | None = None, style: SceneStyle = SceneStyle())` 由 A 在 GUI 线程创建，B 的 MainWindow 接管并负责关闭。GUI 调用 `load_model(source: Path) -> None`、`set_polydata(polydata: vtkPolyData) -> None`、`clear() -> None`、`reset_camera() -> None`。内部池上限 2；请求序号防止旧结果覆盖新选择，窗口的异步路径解析也拥有独立的选择序号。对外信号为 `load_finished = pyqtSignal(Path)`、`load_failed = pyqtSignal(Path, str)`、`status_changed = pyqtSignal(str)`，GUI 接收。窗口不得调用内部 signal bridge 或持有 worker 的 VTK 可变管线。

## 4. ThumbnailWorkflow（A 类接口，B/C 类退出扩展）

```python
class ThumbnailWorkflow(QObject):
    def __init__(
        self,
        service: ModelServicePort,
        renderer: ThumbnailRenderer,
        loader: CadLoader,
        staging_dir: Path,
        *,
        service_thread_safe: bool = True,
        parent: QObject | None = None,
    ) -> None: ...
```

A 注入同一个服务、loader 和已构建的渲染器，`staging_dir=config.staging_dir`。B 的窗口接管 QObject。GUI 调 `request(model_id: int, *, force: bool = False) -> None`、`cancel(model_id: int) -> bool`，接收 `finished = pyqtSignal(int)`、`failed = pyqtSignal(int, str)`、`cancelled = pyqtSignal(int)`。正 ID 才可请求，否则 `ValueError`；同一模型正在处理时普通请求合并，force 仅排队一次重跑；取消清除待重跑并设置当前任务事件，返回是否有在途任务，不承诺撤销已提交的写入。迟到结果按模型 ID 和事件身份过滤。

默认 True 模式：worker 解析绝对路径和网格 → GUI 离屏渲染至 `staging/thumbnails-tmp/<session_id>` → worker 调 `set_thumbnail()` 并在 finally 删除临时 PNG → GUI 回报。专用池上限 2。False 模式仍保留现有接口，服务解析路径和登记在 GUI 线程，解析仍在 worker；真实应用用 True。失败时保留原模型和已登记旧图。关闭和临时文件生命周期见第 5 节。

## 5. 新增 UI 生命周期契约（C 类，尚未实现）

预览和工作流各提供下列同名接口。A 不调用组件的线程池、标志位或私有 Slot。B 负责机制实现和测试。

```python
shutdown_finished = pyqtSignal()

def begin_shutdown(self) -> None: ...
```

- 均由 GUI 线程使用。调用立即进入 closing、停止接受新任务、取消待重跑和作废旧结果，并快速返回。可重复调用，生命周期结束信号每个实例最多发一次。即使已空闲，也通过排队方式报告完成，窗口在调用前连接信号。
- 停止在 GUI 渲染回调里提交新登记任务。已入池任务允许按取消事件快速退出或运行到安全点，已进入 SQLite 的提交/回滚照常完成。临时 PNG 在登记任务成功入队前归 GUI 渲染侧所有，取消或入队失败时由该侧清理；成功入队后归登记任务所有，即使尚未启动或因取消跳过登记，也须由其 finally 清理。不得清空队列后遗弃唯一清理所有者，也不得提前删除仍由任务持有的 PNG。
- 主线程通过短间隔计时调度进行**非阻塞**的池完成检查，例如由 B 内部使用 `waitForDone(0)`；保持事件循环运行，尤其不能等一个仍依赖 GUI 渲染/回调的任务。轮询超时可提示用户仍在收尾，不得将超时当作任务结束或强删在用目录。
- 通过私有结果登记或等价机制跟踪已投递、尚未消费的 GUI 结果。终态登记先于投递，结算必须恰好一次；投递失败时由当时的所有者安全释放并结算。进入 closing 后，已排队的结果仍须被消费或显式安全清退，处理器在触碰控件、场景或启动下游任务前检查 closing 和请求身份，只做释放、清理和结算。断开连接或线程池已空均不能证明先前排队结果已处理。
- 尚未投递的 VTK 网格由 worker 放弃引用；已投递的迟到 `vtkPolyData` 由接收端在 GUI 线程丢弃队列所持引用，不再附加到场景、不渲染，也不得由 worker 继续访问。交互器、renderer、场景及渲染窗口的释放仍由 GUI 线程执行。
- 各组件仅在后台任务全部结束、待处理结果全部消费或安全清退、组件所属资源清理完成后，才发出一次 `shutdown_finished()`。预览在 GUI 清空场景、移除 renderer、Finalize 交互器；Workflow 清理本实例会话目录。清理未完成时记录并保持 closing，可重试，不以超时或失败记录代替完成。进入终态后不再投递结果，迟到回调不得访问正在销毁的 Qt/VTK 对象。
- 保留已有 `ModelPreviewWidget.shutdown(timeout_ms: int = 3000) -> None` 与 `ThumbnailWorkflow.shutdown(timeout_ms: int = 5000) -> None` 的有界兼容用途。当前两者调用 `waitForDone(timeout_ms)` 且不返回 drain 结果；预览即使超时也继续释放 GUI 资源，Workflow 超时保留目录。正式主窗繁忙关闭和工作线程不得调用该同步路径，也不得在异步 drain 期间混用。已有测试的同步兼容调用纳入回归。

## 6. MainWindow 与 App 冻结建议

以下 MainWindow 是计划新增；签名是 A/B 编码交界，以总控批准为生效条件。

```python
class MainWindow(QMainWindow):
    shutdown_finished = pyqtSignal()

    def __init__(
        self,
        service: ModelServicePort,
        preview: ModelPreviewWidget,
        thumbnail_workflow: ThumbnailWorkflow,
        parent: QWidget | None = None,
    ) -> None: ...

    def begin_shutdown(self) -> None: ...
    def closeEvent(self, event: QCloseEvent) -> None: ...
```

A 创建，B 实现。窗口通过 Qt 父子关系接管 preview、Workflow，不重建任何核心对象。公开启动用继承的 `show()`，应用的“退出”操作统一调用继承的 `close()`。窗口级 `begin_shutdown()` 幂等，首次关闭事件先忽略并停止接收新工作。MainWindow 用私有任务记录按 ID 跟踪自身业务 worker：提交前登记，提交失败或未启动即取消时结算；已启动任务须在事务及文件工作结束后报告终态。GUI 收到终态后处理或安全清退其待处理回调与载荷，再从关闭账目移除；不能把发出 worker 完成信号等同于 GUI 已处理。

窗口等待自身全部任务及待处理结果结算、两个组件的完成信号，以及本窗口的清理完成，才发一次 `shutdown_finished()` 并排队重试关闭。关闭后的回调不访问正在销毁的 Qt/VTK 对象。上述跟踪、信号消费和清理均使用内部机制，保留已列构造、方法及信号，不增加公共接口。

窗口接线约定：`load_finished(Path)`、`load_failed(Path, str)`、`status_changed(str)` 面向当前预览；Workflow 的 `finished(id)`、`failed(id, str)`、`cancelled(id)` 面向当前模型行；三个完成类信号统一在 GUI 消费。以模型 ID/请求序号校验迟到结果。详细绘图、启动和关闭步骤见架构文档。

**App**：继续公开已有的 `def main() -> int`。A 负责创建 QApplication、唯一 config/Database/ModelService、共享 CadLoader、渲染器及两个 UI 组件，再注入 MainWindow，显示窗口并返回事件循环退出码。调用路径不改 `main.py` 的无参转发规则。启动阶段报错返回非零并清理已创建的对象；无任务的半构造资源可使用已有的有界同步关闭。正常运行不得从菜单或业务 worker 直接退出事件循环绕过 MainWindow 的 drain。

### 组装与调用示例

以下为总控批准并实现 MainWindow 后，A 在已创建 QApplication 的 GUI 主线程中使用的装配片段。生产启动的异常边界和清理见架构文档；此处省略导入及错误分支。

```python
config = LibraryConfig.for_workspace(workspace_root)
database = Database(config.data_root)
database.initialize()
loader = CadLoader()
service = ModelService(config, database, loader)
preview = ModelPreviewWidget(loader)
renderer = ThumbnailRenderer(loader)
workflow = ThumbnailWorkflow(service, renderer, loader, config.staging_dir)
window = MainWindow(service, preview, workflow)
window.show()
```

B 的工作流调用示例：在 GUI 接到已提交的导入结果时执行 `workflow.request(record.id)`；完成信号的 GUI Slot 只更新该 ID 的行。用户若再次选择其他模型，旧的异步路径解析结果不得直接触发新的预览加载。

## 7. 现有源码签名清单

以下从基线源码读取。展示可见方法、构造签名、属性和信号，必要时列出模块内部的可见工具。冻结的 dataclass 以字段声明体现自动构造参数。`ModelRepository`、`CategoryRepository`、`TagRepository` 均继承 `_Repository(session: Session)`，没有额外构造参数。`Session` 暴露三类 Repository 属性但不作为 UI 接口。无自定义构造的异常继承其基类构造；`app.main()` 当前仍为空壳。`...` 仅用于表示当前接口，省略实现。

### `main.py`

```python
def main() -> int: ...
```

### `src/cad_library/app.py`

```python
def main() -> int: ...
```

### `src/cad_library/config.py`

```python
@dataclass(frozen=True)
class LibraryConfig:
    data_root: Path
    @classmethod
    def for_workspace(cls, workspace_root: Path) -> 'LibraryConfig': ...
    @property
    def staging_dir(self) -> Path: ...
```

### `src/cad_library/contracts.py`

```python
@dataclass(frozen=True)
class ModelRecord:
    id: int
    name: str
    format: ModelFormat
    file_path: str
    thumbnail_path: str | None
    description: str
    category_id: int | None
    tags: tuple[str, ...]
    sha256: str
    size_bytes: int
    created_at: str
    updated_at: str

@dataclass(frozen=True)
class Category:
    id: int
    name: str

@dataclass(frozen=True)
class ModelMetadata:
    name: str
    description: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()

@dataclass(frozen=True)
class SearchQuery:
    keyword: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()
    format: ModelFormat | None = None

class ModelServicePort(Protocol):
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord: ...
    def list_models(self, query: SearchQuery=SearchQuery()) -> list[ModelRecord]: ...
    def get_model(self, model_id: int) -> ModelRecord: ...
    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord: ...
    def delete_model(self, model_id: int) -> None: ...
    def resolve_model_path(self, model_id: int) -> Path: ...
    def resolve_thumbnail_path(self, model_id: int) -> Path | None: ...
    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord: ...
    def export_model(self, model_id: int, destination: Path) -> Path: ...
    def list_categories(self) -> list[Category]: ...
    def create_category(self, name: str) -> Category: ...
    def list_tags(self) -> list[str]: ...

class CadLoaderPort(Protocol):
    def validate(self, source: Path) -> None: ...
```

### `src/cad_library/exceptions.py`

```python
class CadLibraryError(Exception):
    ...

class ModelNotFoundError(CadLibraryError):
    ...

class DuplicateModelError(CadLibraryError):
    def __init__(self, existing_id: int) -> None: ...

class ValidationError(CadLibraryError):
    ...

class StorageError(CadLibraryError):
    ...

class RepositoryError(CadLibraryError):
    ...

class CadParseError(CadLibraryError):
    ...
```

### `src/cad_library/ui/thumbnail_workflow.py`

```python
class ThumbnailWorkflow(QObject):
    finished = pyqtSignal(int)
    failed = pyqtSignal(int, str)
    cancelled = pyqtSignal(int)
    def __init__(self, service: ModelServicePort, renderer: ThumbnailRenderer, loader: CadLoader, staging_dir: Path, *, service_thread_safe: bool=True, parent: QObject | None=None) -> None: ...
    @property
    def session_dir(self) -> Path: ...
    @property
    def is_shutdown(self) -> bool: ...
    def is_in_flight(self, model_id: int) -> bool: ...
    def cleanup_stale_temp_dirs(self) -> int: ...
    def request(self, model_id: int, *, force: bool=False) -> None: ...
    def cancel(self, model_id: int) -> bool: ...
    def shutdown(self, timeout_ms: int=5000) -> None: ...
```

### `src/cad_library/ui/widgets/model_preview.py`

```python
class ModelPreviewWidget(QWidget):
    load_finished = pyqtSignal(Path)
    load_failed = pyqtSignal(Path, str)
    status_changed = pyqtSignal(str)
    def __init__(self, loader: CadLoader, parent: QWidget | None=None, style: SceneStyle=SceneStyle()) -> None: ...
    @property
    def state(self) -> PreviewState: ...
    @property
    def status_text(self) -> str: ...
    @property
    def current_source(self) -> Path | None: ...
    @property
    def scene(self) -> ModelScene: ...
    def has_model(self) -> bool: ...
    def set_polydata(self, polydata: vtkPolyData) -> None: ...
    def load_model(self, source: Path) -> None: ...
    def clear(self) -> None: ...
    def reset_camera(self) -> None: ...
    def shutdown(self, timeout_ms: int=3000) -> None: ...
    def showEvent(self, event: QShowEvent) -> None: ...
    def closeEvent(self, event: QCloseEvent) -> None: ...
```

### `src/cad_library/repositories/database.py`

```python
class Database:
    def __init__(self, data_root: Path, *, busy_timeout_ms: int=3000) -> None: ...
    def initialize(self) -> None: ...
    @contextmanager
    def connect(self) -> Iterator[Session]: ...
    @contextmanager
    def transaction(self) -> Iterator[Session]: ...
```

### `src/cad_library/repositories/records.py`

```python
def require_id(value: int) -> None: ...
def normalized_name(value: str) -> str: ...

class Session:
    def __init__(self, connection: sqlite3.Connection, *, writable: bool) -> None: ...

class _Repository:
    def __init__(self, session: Session) -> None: ...

class ModelRepository(_Repository):
    def get_by_id(self, model_id: int) -> ModelRecord | None: ...
    def find_by_sha256(self, sha256: str) -> ModelRecord | None: ...
    def search(self, query: SearchQuery) -> list[ModelRecord]: ...
    @_write
    def insert(self, *, name: str, description: str, category_id: int | None, tag_ids: tuple[int, ...], format: ModelFormat, file_path: str, sha256: str, size_bytes: int, created_at: str) -> ModelRecord: ...
    @_write
    def update_metadata(self, model_id: int, *, name: str, description: str, category_id: int | None, tag_ids: tuple[int, ...], updated_at: str) -> ModelRecord: ...
    @_write
    def delete(self, model_id: int) -> None: ...
    @_write
    def update_thumbnail_path(self, model_id: int, thumbnail_path: str) -> ModelRecord: ...

class CategoryRepository(_Repository):
    def list_all(self) -> list[Category]: ...
    def get_by_id(self, category_id: int) -> Category | None: ...
    @_write
    def create(self, name: str) -> Category: ...
    @_write
    def rename(self, category_id: int, name: str) -> Category: ...
    @_write
    def delete(self, category_id: int) -> None: ...

class TagRepository(_Repository):
    def list_names(self) -> list[str]: ...
    @_write
    def get_or_create_ids(self, names: tuple[str, ...]) -> dict[str, int]: ...
    @_write
    def rename(self, tag_id: int, name: str) -> str: ...
    @_write
    def delete(self, tag_id: int) -> None: ...
```

### `src/cad_library/services/model_service.py`

```python
class ModelService:
    def __init__(self, config: LibraryConfig, database: Database, cad_loader: CadLoaderPort) -> None: ...
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord: ...
    def list_models(self, query: SearchQuery=SearchQuery()) -> list[ModelRecord]: ...
    def get_model(self, model_id: int) -> ModelRecord: ...
    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord: ...
    def delete_model(self, model_id: int) -> None: ...
    def resolve_model_path(self, model_id: int) -> Path: ...
    def resolve_thumbnail_path(self, model_id: int) -> Path | None: ...
    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord: ...
    def export_model(self, model_id: int, destination: Path) -> Path: ...
    def list_categories(self) -> list[Category]: ...
    def create_category(self, name: str) -> Category: ...
    def list_tags(self) -> list[str]: ...
```

### `src/cad_library/core/storage/files.py`

```python
class FileStorage:
    def __init__(self, config: LibraryConfig) -> None: ...
    def path_for(self, relative: str) -> Path: ...
    def existing(self, relative: str) -> Path: ...
    @contextmanager
    def stage_copy(self, source: Path, suffix: str) -> Iterator[Path]: ...
    @staticmethod
    def digest(staged: Path) -> tuple[str, int]: ...
    @staticmethod
    def validate_png(staged: Path) -> None: ...
    @staticmethod
    def new_path(folder: str, suffix: str) -> str: ...
    def publish(self, staged: Path, relative: str) -> None: ...
    def remove(self, relative: str) -> None: ...
    def export(self, relative: str, destination: Path) -> Path: ...
```

### `src/cad_library/core/cad/file_checks.py`

```python
def check_source_file(source: Path, expected: ModelFormat) -> None: ...
```

### `src/cad_library/core/cad/formats.py`

```python
def detect_format(source: Path) -> ModelFormat: ...
```

### `src/cad_library/core/cad/loader.py`

```python
class CadLoader:
    def __init__(self, mesh_params: MeshParameters | None=None) -> None: ...
    @property
    def mesh_params(self) -> MeshParameters: ...
    def validate(self, source: Path) -> None: ...
    def load_polydata(self, source: Path) -> vtkPolyData: ...
```

### `src/cad_library/core/cad/mesh_params.py`

```python
def compute_linear_deflection(shape: TopoDS_Shape, params: MeshParameters) -> float: ...

@dataclass(frozen=True)
class MeshParameters:
    relative_linear_deflection: float = 0.001
    min_linear_deflection: float = 0.001
    max_linear_deflection: float = 1.0
    angular_deflection: float = 0.5
    parallel: bool = True
```

### `src/cad_library/core/cad/step_loader.py`

```python
def read_step_shape(source: Path) -> TopoDS_Shape: ...
def triangulate_shape(shape: TopoDS_Shape, params: MeshParameters) -> None: ...
def shape_to_polydata(shape: TopoDS_Shape) -> vtkPolyData: ...
def load_step_polydata(source: Path, params: MeshParameters | None=None) -> vtkPolyData: ...
```

### `src/cad_library/core/cad/stl_loader.py`

```python
def sniff_stl_kind(source: Path) -> Literal['binary', 'ascii']: ...
def load_stl_polydata(source: Path) -> vtkPolyData: ...
```

### `src/cad_library/core/cad/vtk_errors.py`

```python
class VtkErrorCollector:
    def __init__(self, vtk_object: vtkObject) -> None: ...
    @property
    def errors(self) -> tuple[str, ...]: ...
    @property
    def warnings(self) -> tuple[str, ...]: ...
    def __enter__(self) -> VtkErrorCollector: ...
    def __exit__(self, *exc: object) -> None: ...
```

### `src/cad_library/core/rendering/errors.py`

```python
class ThumbnailRenderError(CadLibraryError):
    ...
```

### `src/cad_library/core/rendering/scene.py`

```python
@dataclass(frozen=True)
class SceneStyle:
    model_color: tuple[float, float, float] = (0.7, 0.8, 0.9)
    background: tuple[float, float, float] = (0.15, 0.15, 0.18)
    azimuth_deg: float = 30.0
    elevation_deg: float = 20.0
    feature_angle_deg: float = 30.0

class ModelScene:
    def __init__(self, style: SceneStyle=SceneStyle()) -> None: ...
    @property
    def renderer(self) -> vtkRenderer: ...
    @property
    def style(self) -> SceneStyle: ...
    def has_model(self) -> bool: ...
    def set_polydata(self, polydata: vtkPolyData) -> None: ...
    def clear(self) -> None: ...
    def reset_camera(self) -> None: ...
```

### `src/cad_library/core/rendering/thumbnail.py`

```python
@dataclass(frozen=True)
class ThumbnailOptions:
    size: tuple[int, int] = (256, 256)
    style: SceneStyle = SceneStyle()

class ThumbnailRenderer:
    def __init__(self, loader: CadLoader, options: ThumbnailOptions=ThumbnailOptions()) -> None: ...
    @property
    def options(self) -> ThumbnailOptions: ...
    def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path: ...
    def generate_thumbnail(self, source: Path, output: Path) -> Path: ...
```

### `src/cad_library/core/rendering/vtk_setup.py`

```python
def ensure_vtk_rendering() -> None: ...
```
