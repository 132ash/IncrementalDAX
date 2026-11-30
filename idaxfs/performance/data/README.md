# 最终对比数据

本目录仅保留最终 checkpoint 对比，以及最近轮的启动、内存、读路径、分支、消融和生命周期测量。旧阶段、历史压缩包、中间试跑和重复产物已删除。

| 数据集 | 保留内容 | 入口 |
| --- | --- | --- |
| [checkpoint](20261129-checkpoint-latency/) | 168 个有效样本：首批 75 个、固定输入及追加确认 93 个；另有 6 个 mmap 分段诊断样本 | [轨迹汇总](20261129-checkpoint-latency/final-confirmation-summary/summary.json)、[独立读写](20261129-checkpoint-latency/final-regression-summary/summary.json) |
| [内存与正交对比](20261129-memory-footprint/selected/) | 54 个主矩阵样本，另有 20 个消融、缓存观察、错峰与生命周期样本 | [主汇总](20261129-memory-footprint/selected/final/summary.json)、[补充分解](20261129-memory-footprint/selected/detail-summary.json) |
| [启动对比](20261129-startup-preparation/final/) | 17 个 S0/S1/OverlayBD 样本：单实例、四实例和独立冷读 | [汇总](20261129-startup-preparation/final/summary.json) |
| [统一正交对比](comparison-20261129.json) / [CSV](comparison-20261129.csv) | S/M 的 344 项指标，保留逐轮配对值与来源 | [结果解释](../RESULTS.md) |

## 数据精简边界

保留测量值、配置、普通 checkpoint 与保存/恢复分段、内存分区、PFN 一致性和内容验证、清理结果、配对身份及全部有效样本，包括慢样本和未达验收项。JSON 去除格式空白，原数值不变。

已删除逐页热映射列表、重复事件流、来源访问诊断轨迹、源码副本、重复内核配置、完整日志、磁盘清单与 prepared 二进制。checkpoint 的趋势文件保留时间戳、内存 current、进程 CPU 和宿主 CPU 采样，仍可重新计算执行段及页报告窗口 CPU。精简清单与验证记录见 [retention.json](retention.json)。

[源码审计](20261129-checkpoint-latency/final-fixed-audit.json)与[功能审计](20261129-checkpoint-latency/functional-audit.json)保留当时完成的检查结果。当前数据集不含重复源码副本，不能再次运行逐文件源码审计；对新实验的完整 `results/` 输出使用 `checkpoint_audit.py`。原始记录内的运行路径属于采集时环境，不代表所有产物仍被保留。

## 重算

在 `incremental-dax/` 执行：

```bash
python3 performance/scripts/consolidated_report.py
```

checkpoint 的完整统计命令见[阶段复现](../../improvement/20261129-checkpoint-latency/TESTING.md)；启动与内存命令见[性能复现](../TESTING.md)。原统计代码直接读取精简后的测量记录，不从展示表格反推样本。

当前输入盘、离线清单和冻结构建仍在 `build/`。固定任务定义及最终文件布局的训练范围在 [benchmarks/fixtures/sparse-agent](../../benchmarks/fixtures/sparse-agent/)，不依赖已删除的旧实验目录。

新实验的完整输出写入 `results/`，生成输入写入 `build/`；只有用于最终或最近轮正交对比的测量与小型元数据进入本目录。不要提交历史归档、源码副本、逐页列表或磁盘镜像。
