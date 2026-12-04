# CAD 模块详细设计 v0.2（Phase 3.3-B01）

- 负责人：AI B（`core/cad`、`core/rendering`、`ui`、`resources`）
- 依据：Phase 3-B02 v0.1 审核意见、Phase 3.3-B01 修订任务书、技术验证报告（`reports/Phase3.3-B01-技术验证报告.md`）、AI A `DATABASE_DESIGN.md` / `DATABASE_API.md` v0.2（只读核查）
- 配套文档：[CAD_API.md](CAD_API.md)（v0.2）
- 状态：**修订稿 v0.2，待总控审核冻结**。文中【实测】表示本轮探针已在本机实际执行通过；【待验证】表示仍需进一步验证。

> 本修订不修改、不扩展任何公共契约。`contracts.py`、`exceptions.py`、`INTERFACES.md` 与 AI A 的数据库设计保持不变。

### v0.1 → v0.2 主要修订摘要

1. **Service 工作线程调用约定（§10.1）**：根据 AI A 的 `DATABASE_DESIGN.md` v0.2 明确已确认的底层并发能力（每工作单元独立连接、文件操作互斥、单进程 OS 锁），并列出待 A 在 `ModelService` 具体实现中书面确认的 4 项及降级策略。
2. **ThumbnailWorkflow 5 步线程流（§12.2）**：调整为“GUI 接请求 → 工作线程查路径并解析 → GUI 线程离屏渲染 → 工作线程 `set_thumbnail` 并删临时文件 → GUI 线程发信号”，明确每步线程与对象生命周期，以及同一 `model_id` 重复请求去重规则。
3. **临时文件管理（§13）**：废除“仅按 24 小时清理”的旧设计；改为基于进程会话子目录 `staging/thumbnails-tmp/<session_id>/` + A 的 `library.lock` 单进程独占保护 + 启动/退出安全清理，彻底避免误删在用文件。
4. **`app.py` 组装与退出释放顺序（§1.4）**：补全 `CadLoader`、`ThumbnailRenderer`、`ThumbnailWorkflow` 的准确构造签名、创建/持有关系和 5 步退出顺序（由 AI A 负责修改 `app.py`）。
5. **性能、生命周期与异步安全（§9、§10、§14）**：补充 `validate` 与 `load_polydata` 重复解析分析、大型 STEP 加载策略、专用 `QThreadPool` 安全退出、预览控件销毁后的 3 层异步回调防护。
6. **技术验证结果回填（§4、§5、§11、§16）**：回填 TV-01/02/03/05/06/07/08 实测数据；修正 OCP 8 `Bnd_Box.Get()` 不可用坑点（改用 `SquareExtent()` / `CornerMin()` / `CornerMax()`）及 VTK 9.6 `SetCells` 弃用问题（改用 `SetData(offsets, connectivity)`）。

---

## 0. 必须遵循的总控原则（逐条落实）

| # | 原则 | 本设计的落实方式 |
|---|---|---|
| 1 | VTK、OCP、Qt 类型不进入公共业务契约 | 三类类型仅出现在 `core/cad`、`core/rendering`、`ui` 内部（§1.3） |
| 2 | `CadLoaderPort.validate` 保持现有签名 | `CadLoader.validate(self, source: Path) -> None` 与 `contracts.py` 完全一致（§6） |
| 3 | 缩略图失败不能导致原始 CAD 文件丢失 | 缩略图在导入成功之后独立执行；失败只发信号和记日志，不调用 `delete_model`、不触碰原文件（§12） |
| 4 | 缩略图第一版规格为 256×256 PNG | `ThumbnailOptions.size = (256, 256)`，PNG、RGB 8 位（§12） |
| 5 | 离屏渲染仍需专项验证 | TV-01 已完成核心实测（有条件通过），人工目视闪窗与无 GPU 环境仍标为未覆盖，保留截图回退方案（§11） |
| 6 | 暂不采用 `OCP.IVtkTools` | 自行实现 OCP 到 `vtkPolyData` 的转换（§4） |
| 7 | 资源目录使用项目根目录 `resources/` | 占位图与样式表放在项目根 `resources/icons/`、`resources/styles/`（§8.5） |
| 8 | staging 路径由 AI A 的配置模块提供 | 由 `app.py` 将 A 配置解析出的 `staging_dir: Path` 注入 `ThumbnailWorkflow`（§1.4、§13） |
| 9 | A、B 使用统一的 `ModelFormat` 规则 | 沿用 `INTERFACES.md` 规则，双方测试用同一对照表锁定；共享函数归属待总控裁定（§6.1、§17） |
| 10 | UI 不直接调用 Repository | UI 仅通过 `ModelServicePort` 与后端交互（§1.2） |
| 11 | 渲染对象必须在 GUI 线程使用 | `ModelScene`、渲染窗口、离屏渲染、PNG 抓取全部留在 GUI 线程（§10） |
| 12 | 不自行修改公共异常和公共 dataclass | 复用公共 `ValidationError`、`CadParseError`、`CadLibraryError`；渲染失败使用 B 私有 `ThumbnailRenderError`（§6.3） |

---

## 1. CAD 模块整体架构

### 1.1 目录与文件（计划）

```text
src/cad_library/
  core/cad/                       # B：CAD 解析（无 Qt、无渲染）
    __init__.py                   # 导出 CadLoader、MeshParameters
    formats.py                    # detect_format()：ModelFormat 规则
    file_checks.py                # check_source_file()：文件层面预检
    mesh_params.py                # MeshParameters、compute_linear_deflection()
    step_loader.py                # read_step_shape / triangulate_shape / shape_to_polydata / load_step_polydata
    stl_loader.py                 # sniff_stl_kind / load_stl_polydata
    vtk_errors.py                 # VtkErrorCollector
    loader.py                     # CadLoader（满足 contracts.CadLoaderPort）
  core/rendering/                 # B：VTK 渲染（无 Qt）
    __init__.py
    vtk_setup.py                  # ensure_vtk_rendering()
    errors.py                     # ThumbnailRenderError（B 私有）
    scene.py                      # SceneStyle、ModelScene
    thumbnail.py                  # ThumbnailOptions、ThumbnailRenderer
  ui/                             # B：Qt 界面
    widgets/model_preview.py      # ModelPreviewWidget、_PreviewLoadTask
    thumbnail_workflow.py         # ThumbnailWorkflow
resources/                        # 项目根目录（原则 7）
  icons/thumbnail_placeholder.png
  styles/
tests/unit/frontend/              # B 的测试
tests/manual/                     # 需要用户确认的 GUI 手动脚本
```

### 1.2 依赖方向

```mermaid
flowchart TD
    subgraph B_UI["ui（B，Qt）"]
        PW["ModelPreviewWidget"]
        TW["ThumbnailWorkflow"]
        UIX["主窗口、对话框"]
    end
    subgraph B_R["core/rendering（B，VTK，无 Qt）"]
        SC["ModelScene"]
        TR["ThumbnailRenderer"]
    end
    subgraph B_C["core/cad（B，OCP 与 VTK 数据，无 Qt、无渲染）"]
        CL["CadLoader"]
        STEP["step_loader"]
        STL["stl_loader"]
    end
    subgraph A_S["services（A）"]
        MS["ModelService 实现 ModelServicePort"]
    end
    subgraph SH["共享（AI A 负责 app.py 组装）"]
        CT["contracts.py"]
        EX["exceptions.py"]
        APP["app.py 组装根"]
        CFG["config.py / logger.py（A）"]
    end
    UIX --> PW
    UIX --> TW
    UIX -->|"ModelServicePort"| MS
    TW --> TR
    TW --> CL
    TW -->|"resolve_model_path / set_thumbnail"| MS
    PW --> SC
    PW --> CL
    TR --> SC
    TR --> CL
    CL --> STEP
    CL --> STL
    MS -->|"CadLoaderPort（注入）"| CL
    APP --> MS
    APP --> CL
    APP --> TR
    APP --> TW
    APP --> UIX
    CFG -.-> APP
    B_C --> EX
    B_R --> EX
    MS --> CT
```

规则：
- `core/cad` 不导入 Qt、不导入 `core/rendering`；`core/rendering` 不导入 Qt。
- A 的 services 仅依赖 `contracts.CadLoaderPort`，不得 `import cad_library.core.cad`。
- UI 不导入 repositories（原则 10）。

### 1.3 类型泄漏边界

| 类型 | 允许出现的位置 | 禁止出现的位置 |
|---|---|---|
| `TopoDS_Shape`、`STEPControl_Reader`、`Bnd_Box`、`Poly_Triangulation` | `core/cad/step_loader.py`、`mesh_params.py` | 其余所有位置 |
| `vtkPolyData` | `core/cad`、`core/rendering`、`ui/widgets`、`ui/thumbnail_workflow.py` | contracts、services、repositories、models |
| `vtkRenderer`、`vtkActor`、`vtkRenderWindow` | `core/rendering`、`ui/widgets` | 同上，也不进入 `core/cad` |
| `QWidget`、`pyqtSignal`、`QVTKRenderWindowInteractor` | `ui` | 同上 |
| `MeshParameters`、`SceneStyle`、`ThumbnailOptions` | B 模块内部及 `app.py` 组装层 | contracts、services |

### 1.4 `app.py` 组装约定与资源释放顺序

总控指定 **AI A 负责最终 `app.py` 组装**，AI B 不直接修改 `app.py`。B 侧提供以下准确构造签名（详见 `CAD_API.md` v0.2）：

```python
# 1. A 初始化 config、logger，取得 database/library.lock，初始化 Database 并完成崩溃恢复
# 2. 创建 CAD 与缩略图组件（顺序如下）
cad_loader = CadLoader(mesh_params=None)                       # 注入 A 的 ModelService（满足 CadLoaderPort）
model_service = ModelService(..., cad_loader=cad_loader)       # A 实现 ModelServicePort
thumbnail_renderer = ThumbnailRenderer(loader=cad_loader, options=ThumbnailOptions())
thumbnail_workflow = ThumbnailWorkflow(
    service=model_service,
    renderer=thumbnail_renderer,
    loader=cad_loader,
    staging_dir=config.staging_dir,                            # Path，由 A 的配置模块提供
    service_thread_safe=True,                                  # 待 A 书面确认；若为 False 则自动降级到 GUI 线程调用 Service
)
thumbnail_workflow.cleanup_stale_temp_dirs()                   # 必须在取得 library.lock 之后、开放 UI 之前调用
# 3. 创建主窗口并注入依赖（主窗口内部创建并持有 ModelPreviewWidget(loader=cad_loader)）
main_window = MainWindow(
    service=model_service,
    cad_loader=cad_loader,
    thumbnail_workflow=thumbnail_workflow,
    resources_dir=config.resources_dir,                        # 项目根 resources/
)
```

| 组件 | 谁创建 | 谁持有 | 生命周期 |
|---|---|---|---|
| `CadLoader` | `app.py`（A） | `ModelService`、`ThumbnailRenderer`、`ThumbnailWorkflow`、`ModelPreviewWidget` 共享同一实例 | 应用全生命周期，无资源需释放 |
| `ThumbnailRenderer` | `app.py`（A） | `ThumbnailWorkflow` 持有 | 应用全生命周期；离屏窗口每次用完即 `Finalize()` |
| `ThumbnailWorkflow` | `app.py`（A） | `MainWindow`（或 `app.py`）持有 | 启动前清残留 → 运行期处理请求 → 退出时 `shutdown()` |
| `ModelPreviewWidget` | `MainWindow`（B） | `MainWindow` 持有 | 主窗口打开期间复用同一控件 → 关闭时 `shutdown()` |

**应用退出时的严格释放顺序**：
1. 主窗口进入 `closeEvent`，停止响应新 UI 操作；
2. 主窗口调用所有 `ModelPreviewWidget.shutdown(timeout_ms=3000)`：取消预览加载任务、断开信号、清理 `ModelScene`、执行 `QVTKRenderWindowInteractor.Finalize()`；
3. 主窗口（或 `app.py` 退出钩子）调用 `ThumbnailWorkflow.shutdown(timeout_ms=5000)`：拒收新请求、等待进行中的加载/登记任务退出、清理当前会话的 `thumbnails-tmp/<session_id>/` 目录；
4. 退出 Qt 事件循环并销毁 `QApplication`；
5. A 侧关闭数据库连接并释放 `database/library.lock`（必须在所有 B 工作线程退出后执行，符合 AI A `DATABASE_DESIGN.md` §5 要求）。

---

## 2. STEP 文件读取流程

```mermaid
flowchart TD
    S["source: Path"] --> F["check_source_file(source, 'step')"]
    F -->|"失败"| VE["ValidationError"]
    F --> L["获取模块级 STEP 读取锁"]
    L --> R["STEPControl_Reader().ReadFile(str(source))"]
    R -->|"状态 != IFSelect_RetDone"| PE1["CadParseError：STEP 解析失败"]
    R --> T["TransferRoots() -> OneShape()"]
    T -->|"转换数为 0 或 shape.IsNull()"| PE2["CadParseError：STEP 不包含可用几何"]
    T --> U["释放锁，返回 TopoDS_Shape"]
    U --> M["triangulate_shape(shape, params)"]
    M --> C["shape_to_polydata(shape)"]
    C --> P["vtkPolyData"]
```

- 【实测，TV-03】中文目录与含空格路径（`中文目录 空格测试\零件 模型\测试方块 01.step`）`ReadFile` 正常返回 `IFSelect_RetDone`，暂不需要 ASCII 临时拷贝回退。
- 【实测，TV-08】4 线程并发执行 12 次 STEP 加载（`ReadFile + TransferRoots + OneShape` 加进程内 `threading.Lock`），耗时 0.084 s，结果 100% 一致，无异常。
- 只读保证：不修改源文件，测试断言前后 SHA-256 一致。

## 3. STL 文件读取流程

1. `check_source_file(source, "stl")` → 失败抛 `ValidationError`。
2. `sniff_stl_kind(source)`（【实测】`vtkSTLReader` 对损坏文件返回错误码 0，必须前置嗅探）：
   - 先按二进制长度公式 `size >= 84 and 84 + 50 * N == size` 判定为 `"binary"`；
   - 否则去掉 BOM 与前导空白后以 `solid` 开头且流式扫描含 `facet`，判定为 `"ascii"`；
   - 否则抛 `CadParseError`。
3. `vtkSTLReader`（`MergingOn` + `VtkErrorCollector` 监听 `ErrorEvent`）→ `Update()`。
4. 检查无 VTK 错误，且 `GetNumberOfPoints() > 0`、`GetNumberOfPolys() > 0`，否则抛 `CadParseError`。
5. `DeepCopy` 到独立 `vtkPolyData` 返回。
- 【实测，TV-03】中文与空格路径下 `vtkSTLReader` 读取正常（762 点，1520 面，错误码 0）。
- 加载路径不依赖 Open3D。

## 4. OCP 到 `vtkPolyData` 的转换

不采用 `OCP.IVtkTools`（原则 6），自行逐面提取：

- 遍历 `TopExp_Explorer(shape, TopAbs_FACE)` → `TopoDS.Face(current)`【实测 OCP 8 无 `Face_s`】→ `BRep_Tool.Triangulation_s(face, loc)`【实测 OCP 8 必须带 `_s`】。
- 若某面 `tri is None`，跳过并计数；全部为 `None` 或总三角形数为 0 抛 `CadParseError`；部分跳过记 warning。
- 节点坐标做 `loc.Transformation()` 变换；`face.Orientation() == TopAbs_REVERSED` 时翻转三角形后两个顶点；索引从 1 转为 0。
- **VTK 9.6 组装方式修正【实测】**：`vtkCellArray.SetCells` 在 VTK 9.6.2 中已弃用并报 `DeprecationWarning`。正式实现改为 `vtkCellArray.SetData(offsets, connectivity)`（`offsets = np.arange(0, n_tris * 3 + 1, 3, dtype=np.int64)`，`connectivity = all_tris.ravel()`），已在 TV-01/TV-02 中实测无警告通过。
- 经 `vtkCleanPolyData` 合并面边界重复点，再 `DeepCopy` 断开管线。
- **PolyData 约定**：仅含三角形；点数和面数均大于 0；不要求带法向；不连任何管线；返回后 loader 不再持有或修改。

## 5. 网格化参数设计

```python
@dataclass(frozen=True)
class MeshParameters:
    relative_linear_deflection: float = 0.001
    min_linear_deflection: float = 1e-3
    max_linear_deflection: float = 1.0
    angular_deflection: float = 0.5
    parallel: bool = True
```

- **OCP 8 包围盒 API 修正【实测，TV-07】**：
  - `BRepBndLib.AddOptimal_s(shape, box)` 与 `BRepBndLib.Add_s(shape, box)` 均可正常调用。
  - **重要坑点**：`Bnd_Box.Get()` 在 OCP 8.0.1.1.0 抛 `TypeError: Unregistered type : Bnd_Box::Limits`，**禁止使用**！
  - 改为使用 `box.IsVoid()` 判空，通过 `math.sqrt(box.SquareExtent())` 直接计算包围盒对角线（或 `box.CornerMin()` / `box.CornerMax()` 获取极值坐标）。实测 `block.step` 对角线为 `53.8516`。
- `linear = clamp(diag * relative_linear_deflection, min_linear_deflection, max_linear_deflection)`；包围盒为空或退化时回退 `min_linear_deflection` 并记 warning。
- 调用 `BRepMesh_IncrementalMesh(shape, linear, False, angular_deflection, parallel)`，未完成（`not IsDone()`）抛 `CadParseError`。

## 6. 文件校验及异常处理

### 6.1 统一 `ModelFormat` 规则（原则 9）

严格遵循 `INTERFACES.md`：扩展名不区分大小写，`.step` / `.stp` → `"step"`，`.stl` → `"stl"`，其余抛 `ValidationError`。A、B 测试使用同一对照表；共享函数归属待总控裁定（§17 Q4）。

### 6.2 文件预检 `check_source_file`

依次检查：`isinstance(source, Path)`（否则 `TypeError`）→ 存在 → 普通文件 → 可读（试读 1 字节）→ 大小 > 0 → 扩展名与 `expected` 匹配；不满足抛 `ValidationError`（消息仅含文件名，不含绝对路径）。

### 6.3 异常映射

| 层 | 异常 | 触发条件 | 来源 |
|---|---|---|---|
| `core/cad` | `ValidationError` | 文件不存在、是目录、不可读、为空、扩展名不支持 | 公共异常 |
| `core/cad` | `CadParseError` | 内容损坏、无法解析、无几何、网格化失败、三角形数为 0 | 公共异常 |
| `core/rendering` | `ThumbnailRenderError(CadLibraryError)` | 离屏渲染失败、全背景色空白图、PNG 写入失败 | **B 私有**，不改 `exceptions.py` |
| `ui` | 不向 Qt 事件循环抛异常 | 捕获并转信号或提示 | — |

说明：AI A 的 `DATABASE_API.md` v0.2 §1 已确认 `CadLoaderPort.validate` 的预期异常为 `ValidationError` 与 `CadParseError`，与本设计一致。第三方异常统一 `raise CadParseError(...) from exc`；`MemoryError` 与 `KeyboardInterrupt` 不吞。

## 7. VTK Renderer 和 Actor 管理

`ModelScene`（`core/rendering/scene.py`，无 Qt）维护固定管线：`vtkPolyData` → `vtkPolyDataNormals`（`FeatureAngle=30`、`SplittingOn`、`ConsistencyOn`、`AutoOrientNormalsOff`）→ `vtkPolyDataMapper` → `vtkActor` → `vtkRenderer`。
- 预览与缩略图共用 `SceneStyle`（模型色 `(0.7, 0.8, 0.9)`、背景 `(0.15, 0.15, 0.18)`、方位角 `30°`、仰角 `20°`、Phong 着色）。
- 更换模型仅替换输入，不重建 renderer/actor；`clear()` 移除 actor 并置空输入；`reset_camera()` 执行 `ResetCamera` → `Azimuth` → `Elevation` → `OrthogonalizeViewUp` → `ResetCameraClippingRange`。

## 8. PyQt6 与 VTK 的集成

1. 运行与测试前须激活 Conda 或在当前会话前置 AgentLearning 环境路径到 `PATH`；代码不修改系统 `PATH`。
2. 在导入 `QVTKRenderWindowInteractor` 前显式设置 `vtkmodules.qt.PyQtImpl = "PyQt6"`。
3. 通过 `ensure_vtk_rendering()` 导入 `vtkmodules.vtkRenderingOpenGL2`、`vtkmodules.vtkInteractionStyle` 完成工厂注册。
4. `ModelPreviewWidget(QWidget)` 内部使用单个 `QVTKRenderWindowInteractor` 与 `vtkInteractorStyleTrackballCamera`。
5. 资源路径（§8.5）：统一使用项目根目录 `resources/`（原则 7），由 `app.py` 注入 `resources_dir: Path`。

## 9. 预览控件生命周期与销毁安全

```mermaid
stateDiagram-v2
    [*] --> Created: __init__（GUI 线程）
    Created --> Idle: 首次 showEvent，Initialize()
    Idle --> Loading: load_model(path)
    Loading --> Showing: 工作线程完成，GUI 线程 set_polydata
    Loading --> Idle: 加载失败，emit load_failed
    Loading --> Loading: 再次 load_model（递增序号，旧结果丢弃）
    Showing --> Loading: load_model(新路径)
    Showing --> Idle: clear()
    Loading --> Idle: clear()（递增序号，取消等待）
    Idle --> ShutDown: shutdown() / closeEvent
    Showing --> ShutDown: shutdown() / closeEvent
    Loading --> ShutDown: shutdown() / closeEvent
    ShutDown --> [*]
```

- **复用单一控件原则【TV-06 依据】**：TV-06 实测 20 次反复创建/销毁 `QVTKRenderWindowInteractor` 虽无 VTK 报错，但 10 次预热后仍有 GDI +39、USER +10 句柄增长。因此主窗口内只创建一个持久 `ModelPreviewWidget`，切换模型只调用 `load_model` / `clear`，不在模型切换时重建控件。
- **销毁后防止异步回调访问已销毁对象的 3 层防护**：
  1. **状态与序号拦截**：`shutdown()` 立即设置 `_is_shutdown = True`、`_cancel_event.set()` 并递增 `_request_seq`。
  2. **弱引用桥接 + 主动断连**：`_PreviewLoadTask(QRunnable)` 不持有 `ModelPreviewWidget` 的强引用，仅持有独立的 `_SignalBridge(QObject)` 弱引用与 `_cancel_event`。`shutdown()` 中主动对 `_SignalBridge` 的 `finished`/`failed` 信号执行 `disconnect()`；任务完成发射信号前检查 `_cancel_event` 与弱引用存活状态，并捕获 `RuntimeError`（防 Qt C++ 对象已删）。
  3. **槽函数双重校验 + 专用线程池等待**：GUI 线程槽函数入口第一行检查 `if self._is_shutdown or seq != self._request_seq: return`；`shutdown(timeout_ms=3000)` 调用控件专用 `QThreadPool.waitForDone(timeout_ms)` 后再执行 `scene.clear()` 与 `interactor.Finalize()`。

## 10. 异步加载与线程安全

### 10.1 Service 工作线程调用约定（与 AI A 确认）

经只读核查 AI A 的 `DATABASE_DESIGN.md` v0.2 与 `DATABASE_API.md` v0.2，确认状态如下：

| 检查项 | 现状 | 来源 / 依据 |
|---|---|---|
| 数据库连接是否每次独立创建 | **已确认：是** | `DATABASE_DESIGN.md` §5：`Database.connect()` / `transaction()` 每工作单元新建并关闭本线程独立连接，禁止跨线程缓存 |
| 文件与写操作并发保护 | **已确认：有** | `DATABASE_DESIGN.md` §5：SQLite 写事务 `BEGIN IMMEDIATE` + `busy_timeout=3000ms`；每库进程内文件互斥区串行保护导入/删除/缩略图换版 |
| `import_model` 工作线程调用 | **底层支持，待 A 最终确认 Service 层** | 数据库与文件锁支持多线程；需 A 确认具体 `ModelService` 类无非线程安全共享可变状态 |
| `resolve_model_path` 工作线程调用 | **底层支持，待 A 最终确认 Service 层** | 只读工作单元 + 路径校验，底层支持每线程独立连接 |
| `set_thumbnail` 工作线程调用 | **底层支持，待 A 最终确认 Service 层** | 文件互斥区 + 写事务保护，底层支持多线程 |
| `ModelService` 实例是否可跨线程共享 | **待 A 书面确认** | 尚未见 `ModelService` 具体类文档，需 A 确认实例无可变共享状态 |

**降级保护**：`ThumbnailWorkflow` 构造参数提供 `service_thread_safe: bool = True`。若 A 最终确认 `ModelService` 某入口暂不支持工作线程调用，`app.py` 传入 `service_thread_safe=False`，此时 `resolve_model_path` 与 `set_thumbnail` 自动退回 GUI 线程执行，仅 CAD 文件解析留在工作线程，无需改动调用方接口。

### 10.2 预览异步与跨线程 `vtkPolyData` 交付

- 【实测，TV-02】工作线程构建 `vtkPolyData` 经队列信号交付 GUI 线程渲染：50/50 次（25 STEP + 25 STL）通过，耗时 0.25 s，VTK 错误 0。
- 约定：交付后工作线程不再触碰该 `vtkPolyData`；GUI 线程在 `set_polydata` 中消费它。
- 预览控件与 `ThumbnailWorkflow` 各自使用**专用 `QThreadPool`**（不混用 `QThreadPool.globalInstance()`），退出时可精确 `waitForDone(timeout_ms)`；超时只记 warning，禁止强杀线程。

## 11. 离屏渲染

- **TV-01 实测结果（有条件通过）**：
  - STEP（`block.step`）离屏渲染出图成功：256×256 RGB，35 色，3015 B，0 错误；
  - 与可见 `QVTKRenderWindowInteractor` 同进程交替渲染 5 次全部成功，0 错误；
  - 50 次连续离屏 50/50 成功，总耗时 7.40 s（均值 147.9 ms）；
  - 30 次预热后资源增量：RSS +17.7 MB，GDI +0，USER +1（句柄稳定）。
- **仍未覆盖项**：无法自动目视确认是否短暂闪现隐藏窗口；未覆盖无独立显卡 / 远程桌面 / 虚拟机环境。因此编码阶段仍保留人工 GUI 确认步骤，并保留“预览窗口截图”作为回退方案。
- 每次 `render_polydata` 在 GUI 线程新建离屏 `vtkRenderWindow`，用完立即在 `finally` 中 `Finalize()`，不与预览窗口共享上下文。

## 12. PNG 缩略图生成与 ThumbnailWorkflow 5 步线程流

### 12.1 规格与单次渲染流程

- 规格（原则 4）：256×256、PNG、RGB 8 位、默认 `SceneStyle`。
- `render_polydata(polydata, output)`（GUI 线程）：检查 `.png` 后缀与父目录存在 → 新建 `ModelScene` 与离屏 `vtkRenderWindow` → `Render()` → `vtkWindowToImageFilter` → 空白像素检测（全背景色判失败）→ `vtkPNGWriter` 写同目录 `*.tmp.png` → 检查错误码为 0 且大小 > 0 → `os.replace` 原子替换 `output` → `finally` 清理残留并 `Finalize()`。

### 12.2 ThumbnailWorkflow 5 步线程流（按总控建议调整）

```mermaid
sequenceDiagram
    participant UI as GUI 线程（UI / ThumbnailWorkflow）
    participant W1 as 工作线程（加载阶段）
    participant SVC as ModelService（A）
    participant CL as CadLoader（B）
    participant TR as ThumbnailRenderer（GUI 线程）
    participant W2 as 工作线程（登记阶段）
    UI->>UI: 1. request(model_id)：检查关闭状态与去重表
    UI->>W1: 2. 提交加载任务
    W1->>SVC: resolve_model_path(model_id)
    SVC-->>W1: stored_path
    W1->>CL: load_polydata(stored_path)
    CL-->>W1: vtkPolyData
    W1-->>UI: QueuedSignal(model_id, polydata)
    UI->>TR: 3. render_polydata(polydata, session_tmp/thumb-<uuid>.png)
    TR-->>UI: tmp_png（丢弃 polydata 引用）
    UI->>W2: 4. 提交登记任务(model_id, tmp_png)
    W2->>SVC: set_thumbnail(model_id, tmp_png)
    SVC-->>W2: ModelRecord（或异常）
    W2->>W2: finally 删除 tmp_png
    W2-->>UI: QueuedSignal(model_id, ok/err)
    UI->>UI: 5. 更新去重表（若需补跑则触发下一轮），emit finished / failed
```

| 步骤 | 所在线程 | 对象生命周期与职责 |
|---|---|---|
| 1. 接收请求 | GUI 线程 | 维护 `_in_flight: set[int]` 与 `_pending_rerun: set[int]`（仅 GUI 线程访问，无锁） |
| 2. 查路径与解析 | 工作线程 | 调用 `resolve_model_path` 与 `load_polydata`；产生的 `vtkPolyData` 通过队列信号移交 GUI 线程后工作线程不再持有 |
| 3. VTK 离屏渲染 | GUI 线程 | 消费 `vtkPolyData`，输出到 `staging/thumbnails-tmp/<session_id>/thumb-<task_uuid>.png`；渲染结束即释放 `polydata` 与离屏窗口 |
| 4. 登记并删临时图 | 工作线程 | 调用 `set_thumbnail(model_id, tmp_png)`；`finally` 中删除 `tmp_png`（不依赖登记成败） |
| 5. 结果回调与补跑 | GUI 线程 | 从 `_in_flight` 移除 `model_id`；若 `model_id` 在 `_pending_rerun` 中且未关闭，自动补跑一轮；否则发出 `finished` 或 `failed` |

- **同一模型重复请求处理**：
  - `request(model_id, *, force: bool = False)`：若 `model_id` 已在 `_in_flight` 中，默认直接合并忽略（避免并发重复渲染和 `set_thumbnail` 竞态）；若 `force=True`（如用户点击“重新生成”），加入 `_pending_rerun`，待当前任务结束后自动补跑一次。
- **失败隔离（原则 3）**：任一步骤失败均只发出 `failed(model_id, message)` 并记日志，绝不调用 `delete_model`，不改动原始 CAD 模型文件。

## 13. 临时文件管理（`staging/thumbnails-tmp`）

废除 v0.1 中“按超过 24 小时盲删”的做法，改为基于 **单进程独占锁 + 进程会话子目录** 的安全机制：

1. **目录结构**：在 AI A 提供的 `staging_dir` 下使用独立子目录 `thumbnails-tmp/`（不与 A 的 `staging/operations/`、`staging/work/` 冲突）。每次应用启动时，`ThumbnailWorkflow` 生成一个进程内唯一的 `session_id`（UUID4 短串），本次运行的所有临时缩略图仅写入 `staging/thumbnails-tmp/<session_id>/thumb-<task_uuid>.png`。
2. **创建与使用**：
   - `staging/thumbnails-tmp/<session_id>/` 在首次需要或初始化时按需创建；
   - 文件名使用随机 UUID，不含模型名，避免路径注入与同进程内不同任务冲突。
3. **正常清理**：每个任务的第 4 步在 `finally` 中删除自己创建的 `thumb-<task_uuid>.png`；若删除遇 `OSError`（如短暂占用），记录 warning，不覆盖原业务结果。
4. **启动清理（安全依据）**：
   - AI A 的 `DATABASE_DESIGN.md` v0.2 §5 明确同一模型库通过 `database/library.lock` 实现 **Windows OS 级单进程排他所有权**；
   - `app.py` 必须在取得 `library.lock` 之后、开放 UI 及提交任何缩略图任务之前，调用 `thumbnail_workflow.cleanup_stale_temp_dirs()`；
   - 此时同库不可能存在其他运行中的实例或活跃缩略图任务，因此可安全删除 `thumbnails-tmp/` 下所有**不属于当前 `session_id`** 的历史会话目录或遗留散文件；若个别文件因外部程序占用无法删除，跳过并记 warning，不阻塞启动。
5. **退出清理**：`ThumbnailWorkflow.shutdown()` 在等待所有工作线程任务完成后，删除当前 `session_id` 目录（空目录或残留文件）；若工作线程等待超时，则**跳过**删除当前 `session_id` 目录，避免误删仍在运行中的任务文件，留待下次启动安全清理。
6. **测试隔离**：单元测试一律向 `ThumbnailWorkflow` 传入 pytest `tmp_path`，不触碰真实 `data/` 目录。

## 14. 性能与资源管理

### 14.1 `validate` 与 `load_polydata` 重复解析性能分析

- 导入后立即生成缩略图并选中预览时，同一模型会被解析 2~3 次：
  1. A 的 `import_model` 调用 `CadLoader.validate(staged_path)`；
  2. B 的 `ThumbnailWorkflow` 调用 `CadLoader.load_polydata(stored_path)`；
  3. 用户选中模型时，`ModelPreviewWidget` 调用 `CadLoader.load_polydata(stored_path)`。
- **结合 TV-05 实测基线评估**：
  - 常见中小模型：`block.step` 单次 0.007 s，`test_sphere.stl` 单次 0.001 s，500k 三角形 STL 仅 0.152 s，重复解析开销可忽略；
  - 较密曲面 STEP（50k 三角形，lin=0.01）：单次 1.874 s，重复 3 次约 5.6 s，用户可感知等待。
- **第一版策略**：保持 `validate` 与 `load_polydata` 无状态解耦，**不跨公共契约缓存 `vtkPolyData`**（避免 `CadLoaderPort` 泄漏 VTK 类型、避免多处路径映射与失效风险）。
- **后续可选优化（不改公共契约）**：在 B 的 `CadLoader` 内部增加按 `(resolved_path, mtime_ns, size_bytes)` 索引的极小 LRU 缓存（容量 1~2 个模型，返回 `DeepCopy`），仅优化“缩略图生成 → 立即预览”的重复解析；此项留待实际大模型实测有明显卡顿后再评估引入。

### 14.2 大型 STEP 文件加载策略

结合 TV-05 实测（50k 三角形 STEP 耗时 1.874 s，瓶颈主要在网格化与 Python 逐面逐点循环提取）：
1. **自适应网格精度**：通过 `compute_linear_deflection` 按包围盒对角线比例并 clamp 到 `[1e-3, 1.0]`，避免大模型用过小绝对公差导致三角形数暴涨。
2. **全异步不阻塞**：预览与缩略图的 STEP 解析全部在工作线程执行，GUI 仅显示加载状态，不阻塞事件循环。
3. **可观测性预警**：单次加载耗时超过 2.0 s 或三角形数超过 200,000 时，记录 warning 日志（含文件名、三角形数、耗时），便于定位性能热点。
4. **后续优化预案（第一版不实现）**：若真实工业复杂 STEP 装配体加载超过可接受阈值，可评估（a）限制最大三角形数或调大 `relative_linear_deflection`；（b）预览与缩略图区分粗/精网格参数。

### 14.3 线程池与内存资源管理

- 专用 `QThreadPool`：`ModelPreviewWidget` 与 `ThumbnailWorkflow` 各自管理专用线程池（建议 `maxThreadCount = 2`），退出时通过 `shutdown(timeout_ms)` 优雅等待，不强杀线程。
- 内存释放：loader 返回独立 `vtkPolyData` 后立即释放 `STEPControl_Reader` / `TopoDS_Shape` / 中间 NumPy 数组；`ModelScene` 切换模型或 `clear()` 时解除旧数据引用；离屏窗口每次 `Finalize()`。
- 日志：使用标准库 `logging.getLogger(__name__)`，由 A 的 `logger.py` 统一配置处理器。

## 15. 单元测试和集成测试方案

- 运行前提：激活 Conda 或临时前置 AgentLearning 到 `PATH`；pytest 9.2.0 已安装，不安装 pytest-qt（GUI 测试自建 `QApplication` fixture）。
- 测试文件规划（均位于 `tests/unit/frontend/`）：
  - `test_formats.py`、`test_file_checks.py`、`test_mesh_params.py`（纯逻辑，无 GUI）
  - `test_stl_loader.py`、`test_step_loader.py`、`test_geometry_conversion.py`、`test_cad_loader.py`（覆盖 TV-03 中文路径、TV-07 `SquareExtent`、TV-08 4 线程并发、无 `DeprecationWarning`）
  - `test_scene.py`、`test_thumbnail.py`（覆盖 256×256 PNG、空白检测、原子替换、无残留）
  - `test_preview_widget.py`（覆盖异步加载、乱序丢弃、`clear`、`shutdown` 幂等、销毁后异步回调不崩溃）
  - `test_thumbnail_workflow.py`（覆盖 5 步线程流、`service_thread_safe=True/False` 两种模式、同 `model_id` 重复请求去重与 `force=True` 补跑、失败不调用 `delete_model`、会话目录启动/退出清理）
  - `tests/manual/preview_manual.py`（手动确认交互流畅、无闪窗、关闭无 GL 报错）
  - `tests/integration/`（共享文件，联调阶段由总控指定负责人编写）

## 16. 技术验证汇总（详见 `reports/Phase3.3-B01-技术验证报告.md`）

| 编号 | 验证项 | 状态 | 结果摘要 |
|---|---|---|---|
| TV-01 | 离屏渲染 | **有条件通过** | STEP 256×256 RGB 成功；与可见 QVTK 交替 5 次通过；50 次 50/50（均值 147.9 ms）；30 次预热后 GDI +0 / USER +1。未覆盖：人工目视闪窗、无 GPU/RDP 环境 |
| TV-02 | VTK 数据跨线程交付 | **通过** | 50/50 次（25 STEP + 25 STL）耗时 0.25 s，VTK 错误 0 |
| TV-03 | 中文与空格路径 | **通过** | OCP `ReadFile` 与 `vtkSTLReader` 均正常读取 |
| TV-04 | 原生日志重定向 | **待验证（低优）** | 当前已用 `VtkErrorCollector` 捕获错误；是否静默原生 stderr/stdout 留待编码阶段按需验证 |
| TV-05 | 性能基线 | **已记录** | block 7 ms；sphere STL 1 ms；500k STL 152 ms；50k STEP 1.874 s；256×256 离屏 148 ms |
| TV-06 | 窗口反复关闭 | **通过（需复用控件）** | 20 次无 VTK 错误（2.52 s）；10 次预热后 GDI +39 / USER +10 → 设计锁定“复用单一预览控件” |
| TV-07 | OCP 包围盒 API | **通过（修正 API）** | `AddOptimal_s` / `Add_s` + `SquareExtent()` / `CornerMin()` / `CornerMax()` 可用；`Bnd_Box.Get()` 报未注册类型错误，已禁用 |
| TV-08 | 并发 STEP 读取 | **通过** | 4 线程 12 次加锁加载 0.084 s，结果 100% 一致 |

## 17. 未解决问题（待总控与 AI A 确认）

| 编号 | 问题 | 现状与 B 的建议 |
|---|---|---|
| Q1 | `CadLoaderPort.validate` 的异常分工（`ValidationError` / `CadParseError`）是否同步写入 `INTERFACES.md` | AI A 的 `DATABASE_API.md` v0.2 已与 B 一致；建议由共享文档负责人同步到 `INTERFACES.md` |
| Q2 | `validate` 是否执行完整网格化 | B 保持完整管线以保证“可导入即可预览”；TV-05 基线已提交供总控评估 |
| Q4 | 统一 `ModelFormat` 规则的共享实现归属 | 待总控指定由 A 或 B 提供，或继续双边实现 + 同一测试表锁定 |
| Q5 | A 的 `config.py` 中 `staging_dir` 与 `resources_dir` 的准确属性名，以及 `app.py` 启动时在取得 `library.lock` 后调用 `thumbnail_workflow.cleanup_stale_temp_dirs()` | 待 A 在 Config/App 设计中确认 |
| Q6 | A 的 `logger.py` 初始化约定 | B 统一使用 `logging.getLogger(__name__)`，处理器由 A 配置 |
| Q7 | `ModelService` 具体类实例是否无可变共享状态、允许跨线程共享及工作线程调用 `import_model` / `resolve_model_path` / `set_thumbnail` | 底层数据库与文件锁已从 A v0.2 确认支持；待 A 对 Service 实例层做最终书面确认（B 已预留 `service_thread_safe` 降级开关） |
| Q9 | `tests/integration/` 集成测试负责人 | 待总控指定 |
| Q10 | TV-01 人工目视确认离屏渲染是否闪现窗口 | 需编码阶段在用户本机执行一次手动脚本确认 |
