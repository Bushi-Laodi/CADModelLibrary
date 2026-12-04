# Phase 5 统一开发规范

版本：1.0 送审稿。接口以 [冻结规格](PHASE5-INTERFACE-SPEC.md) 为准，模块及生命周期看 [架构](PHASE5-ARCHITECTURE.md)，文件归属和执行步骤见 [任务书](PHASE5-DEVELOPMENT-PLAN.md)。遵循仓库 `AGENTS.md`，本文件不代替总控授权。

## 1. Python 与代码风格

- Windows 原生 Conda AgentLearning，Python 3.11.16。项目脚本、pytest 和编译验证一律调用 `D:\SOFT_DOWNLOAD\ANACONDA\envs\AgentLearning\python.exe`，不依赖裸 `python`。启动 GUI 如需 Conda 提供的 DLL 路径，在已准备好的 AgentLearning 环境中运行该绝对路径。无人自行创建环境、安装、升级或卸载依赖。
- 公共方法必须标注参数与返回类型，内部代码也应尽量清晰可检查。用 Path 表达文件系统路径，持久化路径按公共约定使用受管数据根相对 POSIX 字符串。类用 PascalCase，函数、方法和变量用 snake_case，模块常量用 UPPER_SNAKE_CASE。明确内部实现边界，避免为便利暴露私有对象。
- 标准库、第三方、项目模块分组导入；以 `cad_library` 包导入业务模块。只有源码入口负责引入 `src`；禁止其他模块修改 `sys.path` 规避依赖。按需用 `TYPE_CHECKING` 防止仅为注解加载重型组件。Qt、VTK 和 OCP 保留在其所属层或应用组装根。
- 模块和公共对象提供短文档字符串，说明职责。跨线程的操作、构造约束、生命周期、信号、路径副作用及可预期异常须写在接口与实现旁。使用已有代码风格，不做全仓格式化或兼容性重命名。
- Repository 对用户值使用参数化 SQL，不拼接用户输入。已审核的内部常量、占位符序列可用于构造语句。用例控制事务边界，错误回滚，退出时关闭实际资源。
- 对预期故障用已冻结的领域异常；底层包装保留 `raise ... from exc`。GUI 捕获可预计错误并展示用户可理解的信息；不可吞错或返回假成功。意外错误可在 worker 边界记录并发出安全的失败信号，保留追查所需诊断。
- 用标准 logging 按模块建 logger。记录模型 ID、操作名、异常分类和必要的安全文件名，不记录敏感绝对路径、文件内容、SQL 参数或用户数据。堆栈日志也应避免泄露敏感上下文。新日志配置只在组装根或 A 所有的日志模块统一设置，业务模块不自行配置全局日志。

## 2. 架构与线程

- `app.py` 是唯一组装根，MainWindow 通过构造注入 service、preview、workflow。一个进程、一个数据根、一套核心实例。UI 通过 `ModelServicePort` 查询和修改业务，不能直接打开 SQLite、调用 Repository 或操作正式文件。
- GUI 主线程创建 QWidget、更新 Qt 界面、操作预览 renderer/窗口、执行 VTK 离屏渲染。worker 运行 CAD 解析、数据库/受管文件用例和缩略图登记。网格经排队信号交付，交付后后台不再并发访问该对象；线程必须避免持有对方的可变场景和数据库对象。
- 每个线程按工作单元建立自己的 SQLite 连接，写入控制在当前事务，退出关闭。不得把连接、Session 或 Repository 传给另一线程。实例级文件锁不等于跨进程锁。
- 跨线程结果与进度通过 Qt 排队信号返回；由 GUI 核对请求 ID、模型 ID 与 closing 状态。避免对相同信号重复连接。业务任务不持有 QWidget 引用进行直接调用，不在持文件锁时同步等待 GUI。
- 取消为协作式。停止新请求，丢弃过时结果，对已启动事务确认提交或回滚。正式关闭用异步 drain，GUI 不无期限等待线程，不强制杀线程，不把计时超时当成释放资源许可，不用循环调用 `processEvents()` 掩盖死锁。窗口业务 worker 以私有记录跟踪到终态回调结算；已排队结果进入 closing 分支后只清退，不刷新或触发下游任务。迟到 VTK 载荷及未登记 PNG 由冻结规格 §5 指定的所有者释放。只有所有后台任务、待处理结果和资源清理均完成才发 `shutdown_finished()`，关闭后回调不得访问正在销毁的 Qt/VTK 对象；不增加公共接口。

## 3. 目录和数据

- 一个 `LibraryConfig` 注入同一绝对数据根，位置从源码工作区根解析，而非启动目录。默认使用各自 worktree 的 `data/`，内部位置以 [架构 §2](PHASE5-ARCHITECTURE.md#2-对象创建与归属) 为准。
- 数据库位于 `data/database/library.sqlite3`。受管模型位于 `data/models/`，正式缩略图在 `data/thumbnails/`。只有后端发布、删除或读取受管文件，UI 通过公开路径解析方法取得可用绝对路径。
- A 只管理 `data/staging/work/`，B 只管理 `data/staging/thumbnails-tmp/<session_id>/`。传入路径由同一个 config 提供。没有明确的独占保护不清理其他会话；输入源文件和导出目标归调用者，不进回收逻辑。资源目录由源码工作区根解析。
- 测试禁止触碰真实模型库；使用 pytest `tmp_path` 或显式隔离数据根与暂存目录。缺少 GUI 或 OpenGL 时区分自动化通过、跳过和真实桌面未验证，不能伪装通过。

## 4. Git 与验收

- A 使用自己的后端 worktree 和分支，B 使用自己的前端 worktree 和分支。开工前核对 `git status` 与基线提交，保留已有改动。总控负责批准集成策略，AI 不切换或修改对方 worktree，不强推、不自行合并 main。
- 开工前按 [冻结流程](PHASE5-INTERFACE-CHANGE-PROCESS.md) 核对总控独立规范提交的完整 SHA。A、B 采用包含该提交的同一代码基线，并分别确认已读同一版本的五份文档。
- 按 [文件归属表](PHASE5-DEVELOPMENT-PLAN.md#2-文件归属与跨界规则) 工作，共享文件和交叉修改先指定唯一负责人。`tests/integration/` 由 A 独占，B 只提供测试场景、验收建议和问题复现，不直接修改。接口变化先提交 [变更申请](PHASE5-INTERFACE-CHANGE-PROCESS.md)；不能边编码边临时变更公共契约。
- 每项任务按许可独立提交；提交前复核暂存清单和 diff，排除遗留文档、缓存、运行时数据库及输出文件。未经总控批准不提交或推送。每份交付记录编号、修改文件、接口变化、实际命令与结果、并发/关闭验收、未验证项与提交号。
- 例：使用上述解释器执行 `-m pytest -q -p no:cacheprovider --basetemp <独立临时目录>`。完成后比较总控提供的基线，并如实记录警告、跳过与失败；Phase 5 集成验收还须覆盖真实 GUI，不以原有 93 项代替。
