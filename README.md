# CADModelLibrary

**基于 Python、PyQt6、OpenCASCADE 和 VTK 的本地 CAD 三维模型管理系统。**

CADModelLibrary 是一个面向 CAD 模型文件的桌面管理软件，支持 STEP/STP、STL 模型导入、解析、三维预览、缩略图生成、分类管理、元数据编辑和文件导出。

项目采用前后端分层架构，将 CAD 文件解析、模型业务管理、三维渲染和桌面 UI 解耦。

## 1. 项目功能

| 功能模块 | 功能说明 |
|---|---|
| CAD 文件导入 | 支持 STEP/STP、STL 格式 |
| CAD 文件解析 | 使用 OpenCASCADE 和 VTK 处理几何数据 |
| 三维模型预览 | 支持模型显示、旋转、缩放和平移 |
| 缩略图生成 | 自动生成模型缩略图 |
| 模型管理 | 支持新增、编辑、删除和查询 |
| 分类管理 | 支持模型分类和未分类筛选 |
| 搜索功能 | 支持关键词及条件筛选 |
| 文件导出 | 支持 STEP/STP、STL 导出 |
| 数据持久化 | 使用 SQLite 保存模型信息 |
| 异步任务管理 | 后台处理 CAD 解析及业务任务 |
| 资源生命周期 | 支持异步任务清理与安全关闭 |

## 2. 软件界面

主要界面由三个区域组成：

- 左侧：模型分类导航。
- 中间：模型列表及缩略图。
- 右侧：VTK 三维模型预览。

> TODO: 在此处添加软件主界面截图。

## 3. 技术栈

| 技术 | 用途 |
|---|---|
| Python 3.11 | 核心开发语言 |
| PyQt6 | 桌面 GUI |
| OpenCASCADE / OCP | STEP 几何解析 |
| VTK | 三维渲染及模型交互 |
| Open3D | 测试模型生成 |
| SQLite | 本地数据库 |
| pytest | 自动化测试 |
| QThreadPool | 异步任务调度 |
| Git | 版本管理 |

## 4. 系统架构

项目采用分层架构。

```text
CADModelLibrary
│
├── main.py
│
├── src/
│   └── cad_library/
│       ├── app.py
│       ├── config.py
│       ├── contracts.py
│       ├── exceptions.py
│       │
│       ├── core/
│       │   ├── cad/
│       │   ├── rendering/
│       │   └── storage/
│       │
│       ├── models/
│       ├── repositories/
│       ├── services/
│       │
│       └── ui/
│           ├── main_window.py
│           ├── thumbnail_workflow.py
│           ├── widgets/
│           └── dialogs/
│
├── tests/
│   ├── fixtures/
│   ├── manual/
│   ├── unit/
│   └── integration/
│
├── docs/
├── requirements.txt
├── pyproject.toml
└── README.md
```

### 核心模块职责

**Application Layer**

负责应用初始化、配置加载、依赖创建和组件组装。

**Backend Layer**

负责数据库访问、模型业务管理、文件导入导出及数据持久化。

**CAD & Rendering Layer**

负责 CAD 文件解析、几何转换、VTK 场景管理和缩略图渲染。

**UI Layer**

负责主窗口、模型列表、分类导航、三维预览和用户交互。

## 5. 核心处理流程

### 5.1 CAD 文件导入与三维预览

```text
CAD File (STEP / STL)
        │
        ▼
   File Validation
        │
        ▼
     CAD Loader
        │
        ▼
  Geometry Parsing
        │
        ▼
   VTK PolyData
        │
        ▼
    ModelScene
        │
        ▼
  3D Model Preview
```

STEP 文件通过 OpenCASCADE 解析几何数据，STL 文件通过对应的网格加载器读取，最终转换为 VTK PolyData 供渲染使用。

### 5.2 缩略图生成

```text
    Model ID
        │
        ▼
  Load CAD File
        │
        ▼
 Background Parsing
        │
        ▼
  VTK Rendering
        │
        ▼
 Temporary PNG
        │
        ▼
 Thumbnail Registration
        │
        ▼
   Cleanup
```

### 5.3 应用关闭

通过组件间的异步关闭信号和任务状态跟踪，协调业务线程、CAD 解析任务、缩略图工作流和 VTK 资源清理。

## 6. 环境要求

当前已验证的开发环境：

- Windows
- Python 3.11
- Conda
- AgentLearning 环境
- PyQt6、VTK、OCP 等项目运行依赖

项目当前使用 Conda 环境 `AgentLearning` 进行开发和测试。

## 7. 安装与运行

### 7.1 获取项目

```bash
git clone https://github.com/Bushi-Laodi/CADModelLibrary.git

cd CADModelLibrary
```

> 注：上述地址对应主仓库。Phase 5 合并发布后才能从 main 获取完整功能。

### 7.2 配置 Python 环境

当前开发环境使用：

```bash
conda activate AgentLearning
```

对于全新环境，请根据项目 `requirements.txt` 安装依赖，并确保 PyQt6、VTK 和 OCP 等原生依赖能够正常导入。

### 7.3 启动软件

在项目根目录执行：

```bash
python main.py
```

也可以使用指定 Conda 环境：

```bash
conda run -n AgentLearning python main.py
```

## 8. 自动化测试

项目使用 pytest 进行自动化测试。

执行全部测试：

```bash
python -m pytest -v -W default -p no:cacheprovider
```

当前 Phase 5 集成版本测试结果：

| 指标 | 结果 |
|---|---:|
| 测试总数 | 110 |
| 通过 | 110 |
| 失败 | 0 |
| Warning | 1 |
| 执行时间 | 10.68 秒 |

唯一警告来自共享环境中的 dash.testing 插件弃用提示。

## 9. 测试覆盖范围

- CAD Loader 文件解析。
- STEP/STL 格式检查。
- 几何转换。
- VTK Scene 渲染。
- 缩略图生成。
- 临时文件清理。
- ThumbnailWorkflow 异步处理。
- ModelService 业务接口。
- MainWindow 用户交互。
- 搜索、分类及 CRUD。
- 异步关闭和资源清理。

此外，已经完成 Windows 桌面环境下的 STEP/STL 导入、预览、导出及异常处理人工验收。

## 10. 项目文档

更多技术设计和实施说明见：

| 文档 | 内容 |
|---|---|
| [开发规范](AGENTS.md) | 项目开发规则 |
| [公共接口协议](docs/INTERFACES.md) | 公共接口定义 |
| [Phase 5 接口规格](docs/PHASE5-INTERFACE-SPEC.md) | 统一接口设计 |
| [Phase 5 架构设计](docs/PHASE5-ARCHITECTURE.md) | 系统架构 |
| [Phase 5 开发计划](docs/PHASE5-DEVELOPMENT-PLAN.md) | 开发任务与分工 |
| [Phase 5 最终验收](docs/PHASE5-FINAL-ACCEPTANCE.md) | 测试与桌面验收结果 |

## 11. 项目开发状态

当前 Phase 5 已完成：

- 后端应用组装。
- 前端主窗口实现。
- CAD 文件解析与三维预览。
- 缩略图异步工作流。
- 统一接口集成。
- 自动化测试。
- Windows 桌面主要功能验收。

当前工作重点为最终文档整理、Git 主分支整合及正式发布。

## 12. 后续规划

- 增加更多 CAD 文件格式。
- 优化大型模型加载与渲染性能。
- 完善并发任务管理。
- 增加数据库备份与恢复。
- 完善应用打包和安装部署。
- 增强集成测试和异常恢复能力。

---

**CADModelLibrary — Local CAD Model Management System**
