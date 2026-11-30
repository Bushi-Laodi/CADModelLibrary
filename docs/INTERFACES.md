# 公共接口协议 v0.1

以下为拟冻结契约，骨架负责人按此建立 contracts.py；后续变更需要双方与总控协调。Python 3.11，dataclass / Protocol。路径使用 pathlib.Path；数据库与 ModelRecord 保存相对 data 根的 POSIX 字符串；GUI 通过服务解析为绝对路径，不能直接拼接用户输入。

```python
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Literal

ModelFormat = Literal['step', 'stl']

@dataclass(frozen=True)
class ModelRecord:
    id: int
    name: str
    format: ModelFormat
    file_path: str
    thumbnail_path: str | None
    description: str
    category_id: int | None
    tags: tuple[str, ...]
    sha256: str
    size_bytes: int
    created_at: str
    updated_at: str

@dataclass(frozen=True)
class Category:
    id: int
    name: str

@dataclass(frozen=True)
class ModelMetadata:
    name: str
    description: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()

@dataclass(frozen=True)
class SearchQuery:
    keyword: str = ''
    category_id: int | None = None
    tags: tuple[str, ...] = ()
    format: ModelFormat | None = None

class ModelServicePort(Protocol):
    def import_model(self, source: Path, metadata: ModelMetadata) -> ModelRecord: ...
    def list_models(self, query: SearchQuery = SearchQuery()) -> list[ModelRecord]: ...
    def get_model(self, model_id: int) -> ModelRecord: ...
    def update_model(self, model_id: int, metadata: ModelMetadata) -> ModelRecord: ...
    def delete_model(self, model_id: int) -> None: ...
    def resolve_model_path(self, model_id: int) -> Path: ...
    def resolve_thumbnail_path(self, model_id: int) -> Path | None: ...
    def set_thumbnail(self, model_id: int, png_path: Path) -> ModelRecord: ...
    def export_model(self, model_id: int, destination: Path) -> Path: ...
    def list_categories(self) -> list[Category]: ...
    def create_category(self, name: str) -> Category: ...
    def list_tags(self) -> list[str]: ...

class CadLoaderPort(Protocol):
    def validate(self, source: Path) -> None: ...
```

A 实现 ModelServicePort，B 使用其模拟实现开发 UI；模拟数据不能写进正式数据库。A 通过注入 CadLoaderPort 实现导入校验，B 提供具体实现（可复用解析器）。正式组装在 app.py。B 的 CAD 内部接口建议 load_polydata(source: Path) -> vtkPolyData；渲染接口 generate_thumbnail(source: Path, output: Path) -> Path；preview widget 提供 load_model(source: Path) 与 clear()。这些 VTK 类型不进入公共业务契约。

语义：名称去除首尾空白且非空；扩展名大小写不敏感，.stp 归一为 step；关键词匹配名称或描述（不区分大小写的基础文本匹配），分类与格式及标签条件 AND，多个标签全部匹配，默认按 updated_at 降序、id 降序。时间 UTC ISO8601。不存在记录抛 ModelNotFoundError；重复哈希抛 DuplicateModelError（带 existing_id）；非法文件/参数抛 ValidationError；存储失败 StorageError；数据库失败 RepositoryError；CAD 失败 CadParseError，均继承 CadLibraryError。错误信息可展示但不暴露敏感细节。导出 destination 为完整目标文件路径，默认拒绝覆盖。set_thumbnail 复制 PNG 到库内专属路径，不保存外部路径；失败保留原有有效缩略图。

缩略图由 B 在导入成功后生成到临时文件，通过服务登记；A 不直接导入 Qt/VTK 渲染模块。导入失败必须清理新建的暂存文件；源文件始终不修改。详细数据库列、事务和测试在 Phase 3 前进一步定义。
