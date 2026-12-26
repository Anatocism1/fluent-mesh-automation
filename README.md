# Fluent Mesh Automation

面向 Ansys SpaceClaim 与 Fluent 2024 R1 的 Windows 桌面工具：交互式 CAD 边界命名、局部加密、自动网格质量评估和网格序列生成。

## 功能

| 脚本 | 作用 |
| --- | --- |
| [04_name_spaceclaim_faces.py](04_name_spaceclaim_faces.py) | 导入 STEP/STP；三维预览、选面、多选和分组命名；导出带 Named Selections 的 SCDOC。 |
| [05_Fluent241_mesh_optimizer.py](05_Fluent241_mesh_optimizer.py) | 导入 SCDOC；局部加密盒/面等尺寸控制；Fluent Watertight Geometry 网格生成；LHS 初始采样与约束 GP-BO 寻优；质量、网格量和 Pareto 前沿评估；生成多档网格。 |

04 与 05 可以独立运行；05 内置 SpaceClaim 几何读取逻辑，不要求 04 位于同一目录。它们可以按「04 命名 → 05 划分网格」顺序使用。

## 环境

- Windows 64 位，Python 3.11（完整安装，包含 Tcl/Tk）。
- 已安装、具备合法授权的 Ansys SpaceClaim 与 Fluent 2024 R1 (24.1)。
- 若 Ansys 安装在非默认位置，在当前 PowerShell 会话将 AWP_ROOT241 指向实际 v241 安装目录。默认安装位置以及 D 盘常见安装路径也会被检测。
- 不随本项目分发 Ansys 程序、许可证、模型或研究数据。

## 安装

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 若未找到 Ansys，按实际安装路径修改：
# $env:AWP_ROOT241 = 'C:\Program Files\ANSYS Inc\v241'
```

可先验证依赖及算法（不启动 Fluent 求解器）：

```powershell
.\.venv\Scripts\python.exe 05_Fluent241_mesh_optimizer.py --self-test
.\.venv\Scripts\python.exe 05_Fluent241_mesh_optimizer.py --check-environment
```

05 默认启动时会检查依赖；缺少或损坏的依赖时可能创建独立环境并通过 pip 安装。预先使用上述虚拟环境可减少额外安装。

## 快速开始

1. 运行 04：
   ```powershell
   .\.venv\Scripts\python.exe 04_name_spaceclaim_faces.py
   ```
   选择已有 STEP 流体域，旋转/缩放模型、点击边界面、命名分组并保存 *_named.scdoc。左键拖动旋转，Ctrl+左键拖动平移，滚轮缩放，Ctrl+单击多选。检查各边界的实际含义及分组完整性。
2. 运行 05：
   ```powershell
   .\.venv\Scripts\python.exe 05_Fluent241_mesh_optimizer.py
   ```
   导入 SCDOC，添加所需局部加密规则（例如收缩段、喉部、扩张段、下游观察区），设置全局尺寸、局部范围、边界层、体网格类型和质量约束。支持 tetrahedral、polyhedra、hexcore、poly-hexcore。
3. 配置 LHS 初始采样预算、BO 次数及质量限制，选择输出位置，启动寻优。程序按候选评估网格质量与单元数量，保留可行解，提供 Pareto 前沿及推荐选项。
4. 生成网格序列：程序从符合约束的粗网格开始逐档细化，每档最多 7 次尺寸微调，只有通过质量检查且实际细化比大于 1.3 才进入下一档。失败会停止并保留已接受网格，不跳过失败档。

## 输出

通常在所选位置生成 MeshOptimization_YYYYMMDD_HHMMSS 目录，其中包括网格质量/候选记录、采样及优化图、选中网格及工作流文件。网格序列位于 grid_independence：

- grid_series.csv：每一档最终状态、质量指标、单元数、实际细化比及文件名。
- grid_attempts.csv：各档全部尝试记录，包括失败及错误信息。
- coarse / medium / fine / extra_fine 的 .msh.h5：只有成功生成且通过约束的档位才保存。

线性名义细化比是尺寸设定；实际细化比计算为 (N_fine/N_coarse)^(1/3)。网格质量和细化比合格并不代表流场结果已网格无关，仍须在相同物理条件下求解、比较目标量并进行必要的 GCI 或其他验证。

## 项目边界与注意事项

- 本项目生成网格，不替代 CFD 物理模型设置、边界条件核查、网格无关性验证或实验验证。
- 仅验证了 Fluent 24.1 相关工作流；其他版本的 API 和 Meshing 命令可能不同。
- 首次运行要安装正确软件、确认许可证、预留磁盘及内存。建议先从较小模型和较少候选开始。
- 科研开发项目。未指定开源许可证，不授予第三方再分发或使用许可；第三方依赖及 Ansys 产品遵循其自身许可证。

## 联系与交流

交流或代充AI添加QQ：3384023060

## 版本记录

见 [CHANGELOG.md](CHANGELOG.md)。当前版本为首个仓库快照 v0.1.0。
