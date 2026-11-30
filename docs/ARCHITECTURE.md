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

SQLite 每线程使用独立连接，启用外键；写入通过事务。文件与 DB 无法共享事务，导入先写 staging、验证、移动并提交元数据，失败补偿清理；删除采用可恢复暂存策略，后续设计崩溃恢复。缩略图可重建，不作为导入成功的必要条件。采用 SHA-256 判断完全相同文件；同哈希初版拒绝重复导入并返回已有记录，不判定几何等价。

CAD 路线：STEP 经 OCP 网格化转 vtkPolyData；STL 直接 vtkSTLReader；Open3D 辅助处理非强制依赖于每次读取。Qt 交互窗口由 B 管理。耗时业务后续放工作线程，涉及 GUI 的渲染在 GUI 线程或经验证的独立渲染路径，禁止跨线程共享活动 Qt/VTK 窗口。
