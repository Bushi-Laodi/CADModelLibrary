# Phase 5 应用架构

版本：1.0 送审稿，基线 `integration/phase5@ad65f30`。构造、信号与时序的约束以 [接口冻结规格](PHASE5-INTERFACE-SPEC.md) 为准。本文图中的 MainWindow、正式 App 组装和异步 drain 属于待实现设计。`docs/PHASE5-APPLICATION-INTEGRATION.md` 保留为前一轮核查记录；新关闭方案通过总控审核后取代旧稿建议的忙时同步关闭。

## 1. 整体模块依赖

```mermaid
flowchart LR
    Main["main.py"] --> Root["app.py 组装根"]
    Root --> Window["MainWindow"]
    Window --> Port["ModelServicePort"]
    Port -. 由其实现 .-> Service["ModelService"]
    Service --> DB["Database / Session"]
    DB --> Repo["Repository / SQLite"]
    Service --> Store["FileStorage"]
    Service --> CadPort["CadLoaderPort"]
    CadPort -. 由其实现 .-> Cad["CadLoader / STEP / STL"]
    Window --> Preview["ModelPreviewWidget"]
    Window --> Flow["ThumbnailWorkflow"]
    Flow --> Port
    Preview --> Cad
    Flow --> Cad
    Flow --> Renderer["ThumbnailRenderer"]
    Preview --> Scene["ModelScene"]
    Renderer --> Scene
    Renderer --> Cad
```

后端不导入 Qt UI、VTK 或具体 CadLoader，只依赖注入的 `CadLoaderPort`；UI 通过 `ModelServicePort` 访问库，数据库和受管文件均不可绕过 Service。业务协议不能出现 QWidget、VTK 或 OCP 类型。

## 2. 对象创建与归属

```mermaid
flowchart TD
    Root["A：app.py 唯一组装根"] --> Qt["QApplication"]
    Root --> Cfg["一个 LibraryConfig"]
    Cfg --> DB["一个 Database"]
    Root --> Cad["一个 CadLoader"]
    Cfg --> Service["一个 ModelService"]
    DB --> Service
    Cad --> Service
    Cad --> Preview["ModelPreviewWidget"]
    Cad --> Renderer["ThumbnailRenderer"]
    Cad --> Workflow["ThumbnailWorkflow"]
    Cfg -- staging_dir Path --> Workflow
    Service --> Workflow
    Renderer --> Workflow
    Qt --> Window["MainWindow"]
    Preview --> Window
    Workflow --> Window
    Service -- ModelServicePort --> Window
```

A 在主线程创建 Qt 对象，先用默认 parent，MainWindow 创建后通过 Qt 布局接管预览、通过 parent 接管工作流。MainWindow 持有两组件，并且是正常关闭的协调者；组装根保留服务、loader、config 和 Database 直至事件循环退出。一个应用进程只组装一套对象；数据库工作单元仍按调用独立创建连接。测试可以在独立数据根上组装自己的对象。图中 Database 不代表单个连接。

| 根与目录 | 管理责任和创建时机 |
| --- | --- |
| worktree 根 | A 通过源码文件位置定位，不依赖当前目录。默认用 `LibraryConfig.for_workspace(workspace_root)`，测试可传隔离的绝对数据根。 |
| `data/database/library.sqlite3` | Database.initialize 创建父目录并建库或验证应用标识、Schema 1 和外键。 |
| `data/models/`、`data/thumbnails/` | 后端 FileStorage 发布文件时建目录。数据库保存相对路径。 |
| `data/staging/work/` | FileStorage 创建并清理自己的操作暂存目录。 |
| `data/staging/thumbnails-tmp/<session_id>/` | A 由同一 config 注入 `staging_dir: Path`；B 的 Workflow 按需创建、管理自身会话与临时 PNG。 |
| worktree 的 `resources/icons/` 与 `resources/styles/` | B 的源码资源。当前只有占位，可用 Qt 默认样式演示；以后路径从 worktree 根解析，不放入 data。 |

## 3. 窗口结构

主窗口顶部放导入、搜索、刷新、编辑、删除和导出，左侧显示分类和“全部模型”，中间模型列表显示名称、格式、大小和缩略图，右侧嵌入现有预览。搜索与筛选调用公共 `list_models()`；元数据和行关联始终以模型 ID 为主。状态栏用预览和工作流信号提供反馈。“仅未分类”的客户端过滤与异常表现以接口规格为准。

## 4. 数据导入

```mermaid
flowchart TD
    Pick["GUI 选源文件与元数据"] --> Worker["业务 worker 调 import_model"]
    Worker --> Copy["Storage 暂存副本并计算 SHA-256"]
    Copy --> Dup{"库内已有同哈希"}
    Dup -- 是 --> Old["DuplicateModelError：GUI 可定位 existing_id"]
    Dup -- 否 --> Validate["CadLoaderPort.validate 暂存副本"]
    Validate --> Write["写工作单元建立记录、发布受管文件、提交"]
    Write --> Result{"成功提交"}
    Result -- 是 --> UI["GUI 刷新列表，再请求缩略图"]
    Result -- 否 --> Keep["回滚并按引用确认补偿；源文件保留"]
```

实际 Service 保持数据库唯一约束处理竞态。临时复制或 CAD 校验提前失败时不建正式记录。已有普通失败补偿，首版不承诺全库进程崩溃恢复或跨进程互斥。

## 5. 模型预览

```mermaid
flowchart LR
    Select["GUI 选中模型并更新选择序号"] --> Resolve["业务 worker 调 resolve_model_path"]
    Resolve --> Current{"GUI 检查 ID 和选择序号"}
    Current -- 最新 --> Load["GUI 调 preview.load_model"]
    Current -- 过期 --> Ignore["丢弃迟到结果"]
    Load --> Mesh["预览池解析独立 vtkPolyData"]
    Mesh --> Render["GUI 检查内部请求序号并更新场景"]
    Render --> Notify["预览信号更新状态"]
```

两个序号解决不同阶段的乱序。无选择或删除成功时清空；路径查询之后文件仍可能被删除，错误进入正常反馈。GUI 不直接访问 database 或从相对路径拼接真实文件位置。

## 6. 缩略图生成

```mermaid
flowchart TD
    Request["GUI 请求 model_id 并检查是否在途"] --> Load["加载 worker 解析绝对路径、读取网格"]
    Load --> Render["GUI 处理排队结果，离屏渲染到会话 PNG"]
    Render --> Register["登记 worker 调 set_thumbnail"]
    Register --> Cleanup["登记任务 finally 清理临时 PNG"]
    Cleanup --> Outcome["GUI 按 ID 接收成功、失败或取消"]
    Outcome --> View["刷新该模型缩略图或保留占位"]
```

真实服务采用 `service_thread_safe=True`，两个阶段各自使用独立工作单元。取消后仍有已提交的新图时，以持久化状态为准。缩略图生成失败不回滚导入，也不覆盖旧缩略图。跨会话清理需要源码注明的库独占锁，当前没有该锁，启动不调用。

## 7. 应用启动

```mermaid
flowchart TD
    Main["main.py 定位 src 并调用 app.main"] --> Gui["创建 QApplication"]
    Gui --> Config["用源码位置解析工作区根与数据根"]
    Config --> Init["Database.initialize"]
    Init --> Check{"初始化成功"}
    Check -- 否 --> Fail["可理解的启动错误、清理已构造对象并返回非零"]
    Check -- 是 --> Build["CadLoader → ModelService → Renderer、Preview、Workflow"]
    Build --> Window["注入 MainWindow、连接信号"]
    Window --> Loop["show、异步首次加载、QApplication.exec"]
```

保留 `main.py` 现有转发方式。当前 [run-python.cmd](../run-python.cmd) 仍运行 CAD 手工脚本，不作为桌面入口验收命令。默认执行入口为 AgentLearning 解释器运行 `main.py`。导入模块本身不创建运行时数据目录、应用或窗口。

## 8. 应用关闭

```mermaid
flowchart TD
    Close["关闭窗口或菜单退出"] --> Gate["首次 closeEvent 忽略事件、禁用新请求"]
    Gate --> WindowJobs["关闭业务入口，跟踪每项 worker 和排队结果"]
    Gate --> Preview["Preview.begin_shutdown"]
    Gate --> Workflow["Workflow.begin_shutdown"]
    Preview --> Poll["GUI 持续处理事件并非阻塞检查排空"]
    Workflow --> Poll
    Poll --> Assets["任务终结且结果结算后，由资源所有者清理"]
    Assets --> Signals["接收两个组件的 shutdown_finished"]
    WindowJobs --> Done{"所有任务、待处理结果和资源清理均完成"}
    Signals --> Done
    Done -- 否 --> Wait["维持 closing，超时可显示提示"]
    Wait --> Done
    Done -- 是 --> Accept["窗口发一次完成信号、排队重试关闭并接受"]
    Accept --> Exit["最后一个窗口关闭、返回应用退出码"]
```

已有同步 `shutdown()` 在 GUI 上调用有限时的 `waitForDone`，也不返回成功排空标志。正常繁忙退出不能依赖它。MainWindow 私有记录贯穿业务 worker 提交、取消或事务收尾，以及终态回调结算。GUI 持续处理已排队信号；closing 分支只清退载荷、结算结果，不再刷新或启动登记。未投递 VTK 载荷由 worker 放弃，已投递的迟到网格由 GUI 接收侧释放引用，不进入场景。未成功交给登记任务的临时 PNG 归 GUI 渲染侧；成功入队后由登记任务的 finally 清理，包含取消路径。

两个组件和窗口均以任务结束、排队结果已结算、资源清理完成为各自发送 `shutdown_finished()` 的必要条件。不以断开连接、线程池已空或超时替代完成判断。窗口在排空前保持 Qt/VTK 对象及业务依赖有效，关闭后的回调不访问正在销毁的对象。禁止通过菜单直接调用 `QApplication.quit` 绕过关闭入口。启动失败时若尚无任务，可在 GUI 中用就绪对象的同步关闭完成部分构造清理。

## 9. 线程和风险核查

- SQLite 初始化在启动时执行一次；日常查询、CRUD、路径解析和文件复制位于后台。每个工作单元在创建线程的新连接上启用外键，退出时关闭；应用没有长连接或 `Database.close()`。在同一 ModelService 实例中，文件变更受实例锁保护，写事务由 SQLite 序列化。首版限定同库单进程，未验证跨进程共享。
- CadLoader 可为独立任务共用，STEP 读取和 shape 提取受模块锁；独立网格经排队信号交付 GUI，此后不由 worker 修改。QWidget、预览 renderer、离屏窗口、文件截图及 UI 更新在 GUI 线程。离屏渲染仍可能占用一次 GUI 回合，应记录实测，不承诺任意时延。
- 必须补验收：队列拥挤或大模型下是否能关闭；窗口内没有资源时或构造中途失败时是否可退出；路径解析后文件被删除时能否正常失败；单进程下多线程真实服务与 Workflow 的集成。多进程锁、自动清理遗留会话、批量作业或全库恢复不纳入本轮实施，除非总控另批。
