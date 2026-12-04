# CAD 模块接口规格 v0.2（Phase 3.3-B01）

- 负责人：AI B
- 配套文档：[CAD_DESIGN.md](CAD_DESIGN.md)（v0.2）、`reports/Phase3.3-B01-技术验证报告.md`
- 状态：**修订稿 v0.2，待总控审核冻结**。不修改任何公共业务契约（`contracts.py`、`exceptions.py`、`INTERFACES.md` 均保持 v0.1）。

## 0. 约定

- **公共接口**：仅 `contracts.CadLoaderPort.validate(self, source: Path) -> None` 一项。B 仅提供实现，不新增、不修改公共业务接口。其余接口均为 **B 内部接口**，A 的业务层不得导入。
- **归属分级**：`公共契约`（`contracts.py`）；`B 内部（跨包）`（B 的包间可用及 `app.py` 组装层可用）；`B 内部（包内）`（仅所属包内使用）。
- **异常**：复用 `exceptions.py` 的 `ValidationError`、`CadParseError`，以及 B 私有 `ThumbnailRenderError(CadLibraryError)`。编程错误使用内置 `TypeError`、`ValueError`、`RuntimeError`。
- **线程**：“任意线程”指可在 GUI 或工作线程并发调用；“GUI 线程”指只能在创建 `QApplication` 的主线程调用（原则 11）。
- **PolyData 约定**：仅含三角形；点数和面数均大于 0；不要求带法向；不连任何管线；返回后 loader 不再持有或修改。

---

## 1. 接口总表

| 模块 | 接口 | 种类 | 公共 / 内部 |
|---|---|---|---|
| `contracts.py` | `CadLoaderPort.validate` | Protocol 方法 | **公共契约（已存在，不改）** |
| `core/cad/loader.py` | `CadLoader`、`.validate`、`.load_polydata` | 类 | B 内部（跨包）；`validate` 实现公共契约 |
| `core/cad/formats.py` | `detect_format` | 函数 | B 内部（跨包） |
| `core/cad/file_checks.py` | `check_source_file` | 函数 | B 内部（包内） |
| `core/cad/mesh_params.py` | `MeshParameters`、`compute_linear_deflection` | dataclass、函数 | `MeshParameters` 跨包；函数包内 |
| `core/cad/step_loader.py` | `read_step_shape`、`triangulate_shape`、`shape_to_polydata`、`load_step_polydata` | 函数 | B 内部（包内） |
| `core/cad/stl_loader.py` | `sniff_stl_kind`、`load_stl_polydata` | 函数 | B 内部（包内） |
| `core/cad/vtk_errors.py` | `VtkErrorCollector` | 类 | B 内部（跨包） |
| `core/rendering/vtk_setup.py` | `ensure_vtk_rendering` | 函数 | B 内部（跨包） |
| `core/rendering/errors.py` | `ThumbnailRenderError` | 异常 | B 内部（跨包） |
| `core/rendering/scene.py` | `SceneStyle`、`ModelScene`、`.set_polydata`、`.clear`、`.reset_camera`、`.has_model` | 类 | B 内部（跨包） |
| `core/rendering/thumbnail.py` | `ThumbnailOptions`、`ThumbnailRenderer`、`.render_polydata`、`.generate_thumbnail` | 类 | B 内部（跨包） |
| `ui/widgets/model_preview.py` | `ModelPreviewWidget`、`.load_model`、`.clear`、`.reset_camera`、`.shutdown` | QWidget | B 内部（ui） |
| `ui/thumbnail_workflow.py` | `ThumbnailWorkflow`、`.cleanup_stale_temp_dirs`、`.request`、`.shutdown` | QObject | B 内部（ui / `app.py` 组装） |

---

## 2. CAD Loader（`core/cad/loader.py`）

### 2.1 `class CadLoader`

```python
class CadLoader:
    def __init__(self, mesh_params: MeshParameters | None = None) -> None: ...
    def validate(self, source: Path) -> None: ...
    def load_polydata(self, source: Path) -> vtkPolyData: ...
```

| 项 | 说明 |
|---|---|
| 作用 | 统一加载入口；结构上满足 `contracts.CadLoaderPort` |
| 构造参数 | `mesh_params: MeshParameters | None = None`（为 `None` 时取默认 `MeshParameters()`） |
| 状态与线程 | 仅持有不可变 `MeshParameters`；任意线程构造与并发调用，单实例跨线程共享 |
| 生命周期 | 由 `app.py`（AI A 负责组装）创建**一个**实例，注入 `ModelService`、`ThumbnailRenderer`、`ThumbnailWorkflow`、`MainWindow`；与应用同寿命，无需显式释放 |
| 调用方 | `app.py`（创建）；A 的 `ModelService`（经 `CadLoaderPort`）；B 的 `ModelPreviewWidget`、`ThumbnailRenderer`、`ThumbnailWorkflow` |
| 公共 / 内部 | 类为 B 内部（跨包）；`validate` 实现**公共契约** |

### 2.2 `CadLoader.validate(source: Path) -> None`

| 项 | 说明 |
|---|---|
| 参数 / 返回 | `source: Path` → `None`（AI A `DATABASE_API.md` v0.2 已确认传入 staging 暂存副本） |
| 行为 | `detect_format` → `check_source_file` → 走完整解析与网格化管线 → 检查 PolyData 约定 → 丢弃结果；不修改输入文件 |
| 异常 | `ValidationError`（不存在、目录、不可读、空文件、扩展名不支持）；`CadParseError`（解析失败、无几何、网格化失败、三角形为 0）；`TypeError`（非 `Path`）。第三方异常转为 `CadParseError` 并保留异常链；`MemoryError` 不吞 |
| 线程 | 任意线程；不创建 Qt/VTK 渲染对象；STEP 读取受模块锁保护（TV-08 实测 4 线程通过） |
| 生命周期 | 无状态；返回后不保留任何对象 |
| 调用方 | A 的 `ModelService.import_model` |
| 公共 / 内部 | **公共契约**（签名冻结，原则 2） |

### 2.3 `CadLoader.load_polydata(source: Path) -> vtkPolyData`

| 项 | 说明 |
|---|---|
| 参数 / 返回 | `source: Path` → 满足 PolyData 约定的独立 `vtkPolyData` |
| 行为 | 按 `detect_format` 分发到 `load_step_polydata` 或 `load_stl_polydata` |
| 异常 | 同 `validate` |
| 线程 | 任意线程；TV-02 已实测工作线程构建后通过队列信号交付 GUI 线程（50/50 通过），交付后工作线程不再访问 |
| 生命周期 | 每次重新读取，不缓存 |
| 调用方 | `ModelPreviewWidget` 工作线程任务、`ThumbnailWorkflow` 加载任务、`ThumbnailRenderer.generate_thumbnail` |
| 公共 / 内部 | B 内部（跨包）；禁止进入 `contracts.py` 或 `services/` |

---

## 3. 格式、预检与参数（`core/cad`）

### 3.1 `detect_format(source: Path) -> ModelFormat`

- 规则：遵循 `INTERFACES.md`，`.step` / `.stp`（不区分大小写）→ `"step"`，`.stl` → `"stl"`，其余抛 `ValidationError`；非 `Path` 抛 `TypeError`。
- 线程：任意线程，纯函数。调用方：`CadLoader`、`check_source_file`。归属：B 内部（跨包）。

### 3.2 `check_source_file(source: Path, expected: ModelFormat) -> None`

- 行为：检查 `Path` 类型、存在、普通文件、可读、大小 > 0、格式匹配；失败抛 `ValidationError`（仅含文件名）。
- 线程：任意线程。调用方：`read_step_shape`、`load_stl_polydata`。归属：B 内部（包内）。

### 3.3 `@dataclass(frozen=True) class MeshParameters`

- 字段：`relative_linear_deflection: float = 0.001`、`min_linear_deflection: float = 1e-3`、`max_linear_deflection: float = 1.0`、`angular_deflection: float = 0.5`、`parallel: bool = True`。
- 约束：各项 > 0 且 `min <= max`，否则构造时抛 `ValueError`。
- 线程：不可变，任意线程。调用方：`app.py`（可选）、`CadLoader`、`step_loader`。归属：B 内部（跨包）。

### 3.4 `compute_linear_deflection(shape: TopoDS_Shape, params: MeshParameters) -> float`

- 行为：调用 `BRepBndLib.AddOptimal_s(shape, box)`（TV-07 实测通过），通过 `box.IsVoid()` 判空并用 `math.sqrt(box.SquareExtent())` 求对角线（**禁止使用 `box.Get()`**，OCP 8 抛未注册类型错误）；返回 `clamp(diag * relative, min, max)`，空包围盒回退 `min` 并记 warning。
- 异常：包围盒计算失败 → `CadParseError`。线程：任意线程。调用方：`triangulate_shape`。归属：B 内部（包内）。

---

## 4. STEP Loader（`core/cad/step_loader.py`）

以下函数均为 **B 内部（包内）**，OCP 类型不离开 `core/cad`。

### 4.1 `read_step_shape(source: Path) -> TopoDS_Shape`

- 参数/返回：`source: Path` → 非空 `TopoDS_Shape`。
- 行为：`check_source_file(source, "step")` → 获取模块级 `threading.Lock` → `STEPControl_Reader().ReadFile(str(source))`（TV-03 实测支持中文与空格路径）→ 校验 `IFSelect_RetDone` → `TransferRoots() > 0` → `OneShape()` 非空 → 释放锁。
- 异常：`ValidationError`、`CadParseError`。线程：任意线程（读取阶段加锁，TV-08 实测通过）。生命周期：返回后不缓存。调用方：`load_step_polydata`。

### 4.2 `triangulate_shape(shape: TopoDS_Shape, params: MeshParameters) -> None`

- 参数/返回：`(TopoDS_Shape, MeshParameters)` → `None`（原地写回三角网格）。
- 行为：`compute_linear_deflection` → `BRepMesh_IncrementalMesh(shape, linear, False, params.angular_deflection, params.parallel)` → 校验 `IsDone()`。
- 异常：`CadParseError`。线程：任意线程（单 shape 不并发网格化）。生命周期：每 shape 仅网格化一次。调用方：`load_step_polydata`。

### 4.3 `shape_to_polydata(shape: TopoDS_Shape) -> vtkPolyData`

- 参数/返回：已网格化的 `TopoDS_Shape` → 满足 PolyData 约定的 `vtkPolyData`。
- 行为：遍历 `TopAbs_FACE` → `TopoDS.Face` + `BRep_Tool.Triangulation_s` → 坐标变换、REVERSED 翻转、索引转 0 基 → NumPy 批量组装 + `vtkCellArray.SetData(offsets, connectivity)`（替代 VTK 9.6 已弃用的 `SetCells`）→ `vtkCleanPolyData` → `DeepCopy`。
- 异常：`CadParseError`（无三角形或转换异常）。线程：任意线程。调用方：`load_step_polydata`。

### 4.4 `load_step_polydata(source: Path, params: MeshParameters | None = None) -> vtkPolyData`

- 行为：依次调用 `read_step_shape` → `triangulate_shape` → `shape_to_polydata`，返回后释放 shape。
- 异常：`ValidationError`、`CadParseError`。线程：任意线程。调用方：`CadLoader.validate`、`CadLoader.load_polydata`。

---

## 5. STL Loader（`core/cad/stl_loader.py`）与错误收集

### 5.1 `sniff_stl_kind(source: Path) -> Literal["binary", "ascii"]`

- 行为：先按二进制长度公式 `size >= 84 and 84 + 50 * N == size` 判定，再按 ASCII（`solid` 开头且流式含 `facet`）判定；否则抛 `CadParseError`。
- 线程：任意线程，只读。调用方：`load_stl_polydata`。归属：B 内部（包内）。

### 5.2 `load_stl_polydata(source: Path) -> vtkPolyData`

- 行为：`check_source_file(source, "stl")` → `sniff_stl_kind` → `vtkSTLReader`（`MergingOn` + `VtkErrorCollector`，TV-03 实测支持中文与空格路径）→ 校验无错误且点数、面数 > 0 → `DeepCopy`。
- 异常：`ValidationError`、`CadParseError`。线程：任意线程。调用方：`CadLoader.validate`、`CadLoader.load_polydata`。归属：B 内部（包内）。

### 5.3 `class VtkErrorCollector`（`core/cad/vtk_errors.py`）

- 签名：`VtkErrorCollector(vtk_object: vtkObject)`，上下文管理器，提供只读属性 `errors -> tuple[str, ...]`，退出时移除观察者。
- 线程：与被观察 VTK 对象同线程。调用方：`load_stl_polydata`、`ThumbnailRenderer`。归属：B 内部（跨包）。

---

## 6. Rendering（`core/rendering`）

### 6.1 `ensure_vtk_rendering() -> None`（`vtk_setup.py`）

- 行为：幂等导入 `vtkmodules.vtkRenderingOpenGL2` 与 `vtkmodules.vtkInteractionStyle`。失败原样抛 `ImportError`。线程：GUI 线程。归属：B 内部（跨包）。

### 6.2 `class ThumbnailRenderError(CadLibraryError)`（`errors.py`）

- 含义：离屏渲染、空白检测或 PNG 写入失败。B 私有异常，不修改 `exceptions.py`，不跨越服务边界。归属：B 内部（跨包）。

### 6.3 `@dataclass(frozen=True) class SceneStyle`（`scene.py`）

- 字段：`model_color=(0.7, 0.8, 0.9)`、`background=(0.15, 0.15, 0.18)`、`azimuth_deg=30.0`、`elevation_deg=20.0`、`feature_angle_deg=30.0`。线程：任意线程。归属：B 内部（跨包）。

### 6.4 `class ModelScene`（`scene.py`）

```python
class ModelScene:
    def __init__(self, style: SceneStyle = SceneStyle()) -> None: ...
    @property
    def renderer(self) -> vtkRenderer: ...
    def set_polydata(self, polydata: vtkPolyData) -> None: ...
    def clear(self) -> None: ...
    def reset_camera(self) -> None: ...
    def has_model(self) -> bool: ...
```

| 方法 | 参数 / 返回 | 异常 | 线程 | 生命周期与调用方 |
|---|---|---|---|---|
| `renderer` | → `vtkRenderer` | — | GUI 线程 | 供持有者 `AddRenderer` / `RemoveRenderer` |
| `set_polydata(polydata)` | `vtkPolyData` → `None` | `TypeError`、`ValueError`（空数据） | GUI 线程 | 替换 normals 输入，首次加 actor；不调用 `Render()` |
| `clear()` | → `None` | — | GUI 线程 | 移出 actor、清空输入；幂等 |
| `reset_camera()` | → `None` | — | GUI 线程 | `ResetCamera` + `Azimuth` + `Elevation` + `OrthogonalizeViewUp` + `ResetCameraClippingRange` |
| `has_model()` | → `bool` | — | GUI 线程 | 查询是否已加载模型 |

- 归属：B 内部（跨包）。调用方：`ModelPreviewWidget`、`ThumbnailRenderer`。

---

## 7. Thumbnail（`core/rendering/thumbnail.py`）

### 7.1 `@dataclass(frozen=True) class ThumbnailOptions`

- 字段：`size: tuple[int, int] = (256, 256)`（原则 4 第一版固定 256×256；校验范围 16..2048 整数，非法抛 `ValueError`），`style: SceneStyle = SceneStyle()`。线程：任意线程。归属：B 内部（跨包）。

### 7.2 `class ThumbnailRenderer`

```python
class ThumbnailRenderer:
    def __init__(
        self,
        loader: CadLoader,
        options: ThumbnailOptions = ThumbnailOptions(),
    ) -> None: ...
    def render_polydata(self, polydata: vtkPolyData, output: Path) -> Path: ...
    def generate_thumbnail(self, source: Path, output: Path) -> Path: ...
```

| 项 | 说明 |
|---|---|
| 构造与生命周期 | 由 `app.py`（AI A）创建单实例并注入 `ThumbnailWorkflow`；与应用同寿命。每次渲染新建离屏 `vtkRenderWindow`，结束即 `Finalize()`（TV-01 实测 50/50 通过，GDI +0 / USER +1） |
| `render_polydata(polydata, output)` | **GUI 线程**。`output` 须为 `.png`（否则 `ValueError`）且父目录存在（否则 `ThumbnailRenderError`）。空白图、渲染或写入失败均抛 `ThumbnailRenderError`，采用同目录临时文件 + `os.replace` 原子写入，不留残文件 |
| `generate_thumbnail(source, output)` | **GUI 线程**（同步调用 `loader.load_polydata` + `render_polydata`）。异常：`ValidationError`、`CadParseError`、`ValueError`、`ThumbnailRenderError`。用于测试、小文件或回退路径；UI 正常流程使用异步 `ThumbnailWorkflow` |
| 调用方 | `app.py`（创建）、`ThumbnailWorkflow`（调用 `render_polydata`）、前端测试 |
| 公共 / 内部 | B 内部（跨包） |

---

## 8. Preview Widget（`ui/widgets/model_preview.py`）

```python
class ModelPreviewWidget(QWidget):
    load_finished = pyqtSignal(Path)
    load_failed = pyqtSignal(Path, str)

    def __init__(
        self,
        loader: CadLoader,
        parent: QWidget | None = None,
        style: SceneStyle = SceneStyle(),
    ) -> None: ...
    def load_model(self, source: Path) -> None: ...
    def clear(self) -> None: ...
    def reset_camera(self) -> None: ...
    def shutdown(self, timeout_ms: int = 3000) -> None: ...
```

| 项 | 说明 |
|---|---|
| 生命周期 | 由 `MainWindow` 创建并持久复用单一实例（TV-06 依据）；首次 `showEvent` 调用 `Initialize()`；关闭时调用 `shutdown()` |
| 线程 | 构造、所有公有方法及信号均在 **GUI 线程**；文件解析在控件专用 `QThreadPool` 工作线程中执行 |
| `load_model(source)` | 异步提交加载任务并递增 `_request_seq`（旧请求自动作废）；非 `Path` 抛 `TypeError`，已 `shutdown` 抛 `RuntimeError`；文件与解析异常不抛出，转为 `load_failed(source, message)` |
| `clear()` | 递增 `_request_seq` 取消等待、`scene.clear()`、`Render()`；幂等，`shutdown` 后为空操作 |
| `reset_camera()` | `scene.reset_camera()` + `Render()`；`shutdown` 后为空操作 |
| `shutdown(timeout_ms=3000)` | 幂等：设关闭标志与取消事件 → 断开信号桥（防销毁后异步回调）→ `pool.waitForDone(timeout_ms)` → `scene.clear()` → `interactor.Finalize()` → 移除 renderer；`closeEvent` 自动调用 |
| 公共 / 内部 | B 内部（ui） |

---

## 9. 缩略图工作流（`ui/thumbnail_workflow.py`）

```python
class ThumbnailWorkflow(QObject):
    finished = pyqtSignal(int)          # model_id：缩略图已登记成功
    failed = pyqtSignal(int, str)       # model_id，面向用户的错误消息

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
    def cleanup_stale_temp_dirs(self) -> int: ...
    def request(self, model_id: int, *, force: bool = False) -> None: ...
    def shutdown(self, timeout_ms: int = 5000) -> None: ...
```

| 项 | 说明 |
|---|---|
| 创建与持有 | 由 `app.py`（AI A）创建并注入 `MainWindow`；`staging_dir` 直接传入 A 配置解析后的 `Path` |
| `cleanup_stale_temp_dirs()` | **启动阶段（GUI/主线程）**，由 `app.py` 在取得 `database/library.lock` 后、开放 UI 前调用。清理 `staging_dir / "thumbnails-tmp"` 下不属于当前 `session_id` 的历史残留目录/文件，返回清理数量；单个文件被占用时跳过并记 warning，不抛异常阻塞启动 |
| `request(model_id, *, force=False)` | **GUI 线程**。按 5 步线程流执行（§10）：1. GUI 去重检查 → 2. 工作线程 `resolve_model_path` + `load_polydata` → 3. GUI 线程离屏 `render_polydata` 到 `thumbnails-tmp/<session_id>/thumb-<uuid>.png` → 4. 工作线程 `set_thumbnail` 并在 `finally` 删除临时图 → 5. GUI 线程更新去重表并发出 `finished` / `failed`。已 `shutdown` 时直接忽略并记 warning；同 `model_id` 在途时默认合并忽略，`force=True` 记入补跑集合 |
| 降级开关 `service_thread_safe` | 默认 `True`（按总控建议 5 步流）；若 A 最终确认 `ModelService` 某入口不支持工作线程，由 `app.py` 传入 `False`，第 2 步 `resolve_model_path` 与第 4 步 `set_thumbnail` 自动退回 GUI 线程 |
| `shutdown(timeout_ms=5000)` | **GUI 线程**，幂等。拒收新请求、断开信号桥、等待专用 `QThreadPool.waitForDone(timeout_ms)`；仅在所有工作线程确认退出后删除当前 `session_id` 目录（超时则跳过清理并记 warning，留待下次启动清理） |
| 异常与失败隔离 | 所有业务/渲染异常均捕获并转 `failed` 信号，绝不调用 `delete_model`、不修改原始 CAD 文件（原则 3） |
| 公共 / 内部 | B 内部（ui / `app.py` 组装），不新增公共业务契约 |

---

## 10. 跨模块调用关系与 `app.py` 组装

| 调用 | 调用方 → 被调方 | 接口 | 公共 / 内部 | 状态与约定 |
|---|---|---|---|---|
| 导入校验 | A `ModelService.import_model` → B `CadLoader` | `CadLoaderPort.validate(source: Path) -> None` | 公共契约 | **已对齐**（A `DATABASE_API.md` v0.2 确认传暂存副本，异常为 `ValidationError` / `CadParseError`） |
| 模型导入 | B UI（工作线程）→ A `ModelService` | `ModelServicePort.import_model` | 公共契约 | 底层 DB 与文件互斥已确认支持多线程；待 A 书面确认 `ModelService` 实例可跨线程共享 |
| 获取模型路径 | B `ThumbnailWorkflow`（步骤 2 工作线程）/ UI → A | `ModelServicePort.resolve_model_path(model_id) -> Path` | 公共契约 | 同上；不满足时经 `service_thread_safe=False` 退回 GUI 线程 |
| 生成缩略图 | B `ThumbnailWorkflow`（步骤 3 GUI 线程）→ B `ThumbnailRenderer` | `render_polydata(polydata, output) -> Path` | B 内部 | 写入 `staging_dir / "thumbnails-tmp" / <session_id> / thumb-<uuid>.png` |
| 登记缩略图 | B `ThumbnailWorkflow`（步骤 4 工作线程）→ A | `ModelServicePort.set_thumbnail(model_id, png_path) -> ModelRecord` | 公共契约 | 无论成败 `finally` 删临时 PNG；失败保留旧图（INTERFACES 规定） |
| 列表缩略图 | B UI → A | `ModelServicePort.resolve_thumbnail_path(model_id) -> Path \| None` | 公共契约 | `None` 时显示项目根 `resources/icons/` 占位图 |
| 配置与日志 | A `config.py` / `logger.py` → `app.py` → B | `staging_dir: Path`、`resources_dir: Path`、`logging.getLogger(__name__)` | 组装层 | `app.py` 由 AI A 负责修改；B 不修改 `app.py` |

---

## 11. 变更记录

| 版本 | 日期 | 说明 |
|---|---|---|
| v0.1 | 2026-11-30 | Phase 3-B02 初稿 |
| v0.2 | 2026-11-30 | Phase 3.3-B01 修订：补齐 `app.py` 组装签名与退出顺序、ThumbnailWorkflow 5 步线程流与重复请求去重、会话目录临时文件清理、销毁后 3 层防护、TV-01~08 实测回填及 OCP 8 / VTK 9.6 坑点修正 |
