# P2-BASELINE 公共工程骨架 — 仅 AI A 执行

工作目录 D:\SchoolWork\project\CADModelLibrary，main。AI B 此时只读设计文档，不改工程。先检查 git status、已有文件和旧文档；保留用户数据和已有成果。若存在冲突改动则报告，不能覆盖。

1. 根据 ARCHITECTURE 创建 Python 包结构和 __init__.py；已有 C++ 空骨架可在确认无有效内容后移除，其他保留并报告。
2. 将现有测试脚本归档 tests/manual，模型移入 tests/fixtures，更新路径；生成的 PNG 不纳入版本管理。保存现有实际测试代码，缺失的历史测试不得声称已保留。
3. 按 INTERFACES 实现公共 dataclass 与 Protocol 及异常定义（只定义类型，不实现业务）。添加 pyproject.toml、最小 main.py/app.py 占位入口；未实现 GUI 时明确打印骨架状态，不伪装完整应用。保留 run-python.cmd 并记录其实际调用方式。
4. 本地核查 ENVIRONMENT 中的依赖版本；requirements 仅记录确认的直接依赖，pytest 如缺失报告不安装。完善 .gitignore（data、缓存、IDE 配置、生成图片等）。保留 fixture。
5. 编写不依赖 GUI 的基础契约测试；运行 python 导入检查、compileall，pytest 已安装才运行。手动 GUI 测试列出用户可执行命令，不代替用户确认。
6. 输出目录树、文件变更、实际测试结果、环境差异、遗留问题；不提交、不推送、不创建 worktree，等待总控审核。

验收：路径迁移无误、契约可导入、已有代码保留、共享环境无变化、目录结构与文档一致、无未授权业务实现。下一轮 A/B 任务在验收后分别下发。
