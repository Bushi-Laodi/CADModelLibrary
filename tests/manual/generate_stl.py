import open3d as o3d
from pathlib import Path

# 创建三维球体
mesh = o3d.geometry.TriangleMesh.create_sphere(
    radius=10,
    resolution=20
)

# 计算法向量
mesh.compute_vertex_normals()

# 设置保存路径
file_path = Path(__file__).resolve().parent / "generated" / "test_sphere.stl"
file_path.parent.mkdir(parents=True, exist_ok=True)

# 保存 STL 文件
success = o3d.io.write_triangle_mesh(
    str(file_path),
    mesh
)

print("STL 文件生成结果：", success)
print("文件路径：", file_path)
