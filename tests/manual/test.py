import sys
from pathlib import Path

from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout
)

import vtk
import vtkmodules.qt

vtkmodules.qt.PyQtImpl = "PyQt6"

from vtkmodules.qt.QVTKRenderWindowInteractor import (
    QVTKRenderWindowInteractor
)


# ==============================
# 1. 读取 STL 模型
# ==============================

file_path = Path(__file__).resolve().parents[1] / "fixtures" / "test_sphere.stl"

if not file_path.exists():
    raise FileNotFoundError(f"模型文件不存在：{file_path}")

reader = vtk.vtkSTLReader()
reader.SetFileName(str(file_path))
reader.Update()

poly_data = reader.GetOutput()

if poly_data.GetNumberOfCells() == 0:
    raise RuntimeError("STL 模型读取失败")

print("STL 模型读取成功")
print("顶点数量：", poly_data.GetNumberOfPoints())
print("三角面数量：", poly_data.GetNumberOfCells())


# ==============================
# 2. 计算法向量，使模型显示更加平滑
# ==============================

normals = vtk.vtkPolyDataNormals()
normals.SetInputData(poly_data)
normals.ComputePointNormalsOn()
normals.ComputeCellNormalsOn()
normals.SetFeatureAngle(30)
normals.Update()


# ==============================
# 3. 创建 PyQt6 窗口
# ==============================

app = QApplication(sys.argv)

window = QMainWindow()
window.setWindowTitle("CAD Thumbnail Test")
window.resize(1000, 700)

central_widget = QWidget()
layout = QVBoxLayout(central_widget)

window.setCentralWidget(central_widget)


# ==============================
# 4. 创建 VTK 嵌入式组件
# ==============================

vtk_widget = QVTKRenderWindowInteractor(central_widget)
layout.addWidget(vtk_widget)


# ==============================
# 5. 创建 VTK 映射器
# ==============================

mapper = vtk.vtkPolyDataMapper()
mapper.SetInputConnection(normals.GetOutputPort())


# ==============================
# 6. 创建模型 Actor
# ==============================

actor = vtk.vtkActor()
actor.SetMapper(mapper)

# 设置模型颜色
actor.GetProperty().SetColor(0.7, 0.8, 0.9)

# 设置平滑渲染
actor.GetProperty().SetInterpolationToPhong()


# ==============================
# 7. 创建渲染器
# ==============================

renderer = vtk.vtkRenderer()
renderer.AddActor(actor)

# 设置背景颜色
renderer.SetBackground(0.15, 0.15, 0.18)


# ==============================
# 8. 设置渲染窗口
# ==============================

render_window = vtk_widget.GetRenderWindow()
render_window.AddRenderer(renderer)


# ==============================
# 9. 设置鼠标交互方式
# ==============================

interactor = render_window.GetInteractor()

style = vtk.vtkInteractorStyleTrackballCamera()
interactor.SetInteractorStyle(style)


# ==============================
# 10. 初始化并显示模型
# ==============================

window.show()

renderer.ResetCamera()

# 调整相机观察角度
camera = renderer.GetActiveCamera()
camera.Azimuth(30)
camera.Elevation(20)

renderer.ResetCameraClippingRange()

vtk_widget.Initialize()

render_window.Render()


# ==============================
# 11. 获取渲染窗口图像
# ==============================

window_to_image = vtk.vtkWindowToImageFilter()

window_to_image.SetInput(render_window)

window_to_image.SetInputBufferTypeToRGB()

window_to_image.ReadFrontBufferOff()

window_to_image.Update()


# ==============================
# 12. 保存 PNG 缩略图
# ==============================

output_path = Path(__file__).resolve().parent / "generated" / "thumbnail.png"
output_path.parent.mkdir(parents=True, exist_ok=True)

writer = vtk.vtkPNGWriter()

writer.SetFileName(str(output_path))

writer.SetInputConnection(
    window_to_image.GetOutputPort()
)

writer.Write()


# ==============================
# 13. 检查缩略图保存结果
# ==============================

if (
    writer.GetErrorCode() == 0
    and output_path.exists()
    and output_path.stat().st_size > 0
):
    print("缩略图生成成功！")
    print("缩略图路径：", output_path)
    print("图片大小：", output_path.stat().st_size, "Bytes")
else:
    print("缩略图生成失败！")


# ==============================
# 14. 启动 Qt 事件循环
# ==============================

sys.exit(app.exec())
