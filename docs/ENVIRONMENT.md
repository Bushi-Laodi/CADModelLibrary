# 环境基线

Windows，项目 D:\SchoolWork\project\CADModelLibrary，Conda AgentLearning，Python 3.11.16。已验证：SQLite 读写、OCP STEP 读取及三角化、Open3D STL 读写、PyQt6 窗口、VTK 独立/嵌入式渲染、STEP/STL 预览、PNG 生成和打开。

已报告版本：PyQt6 6.11.0、cadquery-ocp 8.0.1.1.0、VTK 9.6.2、Open3D 0.20.0、Pillow 11.1.0、NumPy 2.4.6。版本须由本地 pip show / importlib.metadata 复核再写 requirements.txt；pytest 安装情况未确认。不把整个包含 ML 包的 pip freeze 当项目最小依赖。

```cmd
conda activate AgentLearning
cd /d D:\SchoolWork\project\CADModelLibrary
python --version
python -m pip show PyQt6 cadquery-ocp vtk open3d Pillow numpy pytest
```

已知问题：PyCharm 直接启动时 QtWidgets DLL 加载失败，激活 Conda 后命令行可用；原因未最终证实。现有 run-python.cmd 先检查再保留。OCP 8 中已验证 TopoDS.Face 而非 Face_s；其他 API 以实际运行结果为准。现有 PNG 为有窗口截图，离屏渲染及复杂模型未验证。任何 AI 不得自行升级、重装环境。所有手动 GUI 测试需用户确认。
