# 工程架构 v0.1

模块化单体：UI → Service → Repository / Core；公共数据契约不反向依赖业务实现。app.py 是组装根，负责注入服务、配置与界面。UI 不执行 SQL；Repository 不导入 GUI；CAD 解析与存储不依赖服务。

```text
CADModelLibrary/
  AGENTS.md
  main.py
  pyproject.toml
  requirements.txt
  run-python.cmd
  docs/
    tasks/
  src/cad_library/
    __init__.py
    app.py
    config.py
    logger.py
    exceptions.py
    contracts.py
    models/
    repositories/database.py
    services/
    core/cad/
    core/storage/
    core/rendering/
    ui/main_window.py
    ui/widgets/
    ui/dialogs/
    utils/
  resources/icons/
  resources/styles/
  tests/manual/
  tests/fixtures/
  tests/unit/backend/
  tests/unit/frontend/
  tests/integration/
  data/  # 运行时自动创建，不进 Git
```

src layout：采用 pyproject.toml 声明包；初期通过 main.py 将项目 src 加入 sys.path 后调用应用入口，测试通过 pytest pythonpath 配置或显式 PYTHONPATH；无需改动共享环境。正式打包另行处理。工作区根路径由启动入口解析，不依赖当前工作目录；data 根可配置，默认各 worktree 自己的 data。data 下 database/library.sqlite3、models/、thumbnails/、logs/、backups/、staging/。数据库只保存相对库路径，校验解析后不得越出根目录。源模型与库内文件分开。

同一应用进程可在多个工作线程共享一个 ModelService 实例。每次业务调用中的每个读写工作单元新建并关闭独立 SQLite 连接，启用外键；同一事务内各 Repository 共用该连接。Service 不保存连接，涉及受管文件变更的业务在实例内串行执行。首版同一数据根由一个应用进程使用。导入校验调用 B 提供的 `CadLoaderPort.validate(source: Path) -> None`，参数为保留格式扩展名的暂存副本。耗时调用应由 UI 放在工作线程。

数据根默认是当前 worktree 的 `data/`，`LibraryConfig.staging_dir` 为该数据根的 `staging/`。组装根用同一数据根初始化 Database，再把配置、Database 和 CadLoader 注入 ModelService。组装根向 B 的缩略图流程注入返回 staging 路径的提供函数；B 使用 `thumbnails-tmp/` 并仅清理自身临时 PNG，A 使用 `work/`，开发和测试不共用实际模型库。

文件与数据库使用分开的提交机制。导入校验暂存副本、发布新文件并提交元数据，失败时补偿清理；删除先提交记录删除，再清理库内副本；缩略图提交新引用后才清理旧文件。原始输入文件始终归调用方管理。Phase 3.3-A02 首版覆盖普通异常补偿，只支持 Schema 1，保留 SQLite 默认回滚日志。同库单进程是运行约束，首版不提供进程锁。数据库设计 v0.2 的完整日志状态机和自动崩溃恢复不作为本轮验收条件。SHA-256 用于判断内容完全相同；重复导入抛出 `DuplicateModelError(existing_id)`，调用方可用该 ID 查询已有记录。

CAD 路线：STEP 经 OCP 网格化转 vtkPolyData；STL 直接 vtkSTLReader；Open3D 辅助处理非强制依赖于每次读取。Qt 交互窗口由 B 管理。耗时业务后续放工作线程，涉及 GUI 的渲染在 GUI 线程或经验证的独立渲染路径，禁止跨线程共享活动 Qt/VTK 窗口。
