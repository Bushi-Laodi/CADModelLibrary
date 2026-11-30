# CADModelLibrary — AI 协作规则

开始前阅读 docs/PRODUCT.md、ARCHITECTURE.md、INTERFACES.md、ENVIRONMENT.md、DEVELOPMENT_PLAN.md 及本轮任务书。文档是当前基线；如有矛盾先报告，不自行改变协议。

- A 负责 models 实现（公共契约冻结后不得自行修改）、repositories、services、core/storage、config、logger、exceptions；B 负责 core/cad、core/rendering、ui、resources。各自测试放 tests/unit/backend 或 frontend。
- contracts.py、main.py、app.py、pyproject.toml、requirements.txt、公共文档及集成测试为共享文件，仅总控指定的单一负责人修改。公共接口变更须先提出原因、影响及迁移方案。
- 在指定 worktree 与分支工作，不切换他人分支、不改对方目录、不强制推送、不擅自合并 main。提交前检查 git status 与 diff；用户批准后提交本分支，不自动推送。
- 共用 AgentLearning 环境，不安装、升级或卸载依赖；运行时数据使用本工作区独立目录，测试使用临时目录，禁止操作真实用户模型库。
- Python 类型注解、pathlib、参数化 SQL；日志不得泄露敏感信息。不要吞掉异常，不用空实现伪装成功。界面事件循环不可被耗时任务长期阻塞；Qt/VTK GUI 对象由 GUI 线程管理。
- 每轮报告：任务编号、修改文件、接口变化、实际测试命令与结果、未验证项、遗留问题、提交号（若获准提交）。未运行不得宣称通过。
- 当前只执行明确下发的任务，不提前实现后续功能。
