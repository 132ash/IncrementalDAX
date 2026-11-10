# IDAX 与 OverlayBD：Agent 文件操作对比

目标是在跨实例共享文件页的同时，保持文件访问和 checkpoint 性能。当前方案使用最新 IDAX、同一 guest 内核和 QEMU，对比 OverlayBD。负载来自 Prettier、Sphinx、Xarray 的真实修复任务，保留完整源码目录，只执行文件操作。

**状态：脚本与方案已更新，实验待执行。**

| 入口 | 内容 |
| --- | --- |
| [实验配置](CONFIGURATIONS.md) | 两边配置、6 个场景、轮次和版本 |
| [执行方法](TESTING.md) | 准备源码、预览、测量、汇总与清理 |
| [结果状态](RESULTS.md) | 待测指标及历史结果入口 |
| [负载设计](details/WORKLOADS.md) | Agent 命令、连续两轮编辑和 checkpoint |
| [指标定义](details/METRICS.md) | 文件访问、暂停、持久确认、内存与共享 |
| [脚本](scripts/README.md) | 各入口职责与输出结构 |
| [执行顺序](NEXT_EXPERIMENTS.md) | 验收和分析顺序 |

目录分工：`scripts/` 保存代码，`details/` 保存技术说明，`results/<批次>/` 保存新结果。`history/20261109/`、`data/`、`evidence/` 保存旧微基准文档和证据。旧运行盘已经清理，见[清理记录](evidence/cleanup-20261110/cleanup.json)。
