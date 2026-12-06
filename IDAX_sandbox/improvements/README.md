# 后续优化计划

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| [M1.5 fork 时延优化](M1.5_fork/idax_firecracker_m1_5_fork_latency_plan.md) | VSOCK 快速重连 + 128 KiB 同步预填预算；逐阶段观测、两项 A/B、P3/P4 回归 | [已完成报告](M1.5_fork/experiment/report.md)；early/late 较 M1 −50.2%/−76.6%，early 仍慢于本轮基线 |

当前实测见 [M1.5 报告](M1.5_fork/experiment/report.md)，移植基线见 [M1 报告](../docs/M1-report.md)。各阶段按目录保存计划、实验脚本和精简结果；构建目录、VM 磁盘、原始 runs 和日志留在本地，不进入 Git。
