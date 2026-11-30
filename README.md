# CADModelLibrary

本地 CAD 模型库。当前为 P2-BASELINE 公共工程骨架，应用入口仅报告骨架状态。
开发规则与接口见 [AGENTS.md](AGENTS.md) 和 [公共接口协议](docs/INTERFACES.md)。

在项目根目录使用现有 Conda 环境运行，无需安装源码包：

```cmd
conda run -n AgentLearning python main.py
conda run -n AgentLearning python -m pytest -q
```

`main.py` 可通过绝对路径从其他目录启动。`requirements.txt` 记录已核实的直接运行依赖，
pytest 版本见 `pyproject.toml`；共享环境的依赖变更按项目规则另行审批。

## 阶段一手动验证脚本

- `run-python.cmd` 从项目根目录执行 `conda run --no-capture-output -n AgentLearning python tests\manual\test.py`。它打开交互式 STL/VTK 预览窗口，读取 `tests/fixtures/test_sphere.stl`，并将截图写到 `tests/manual/generated/thumbnail.png`。运行前请确认可打开 GUI，退出时关闭窗口。
- `conda run --no-capture-output -n AgentLearning python tests\manual\generate_stl.py` 将 Open3D 生成的球体写到 `tests/manual/generated/test_sphere.stl`。
- `tests/fixtures/` 保存已有 STEP/STL 样例，`tests/manual/generated/` 为忽略的生成目录。
