# 后续优化计划

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| [M1.5 fork 时延优化](M1.5_fork/idax_firecracker_m1_5_fork_latency_plan.md) | VSOCK 快速重连 + 128 KiB 同步预填预算；逐阶段观测、两项 A/B、P3/P4 回归 | [已完成报告](M1.5_fork/experiment/report.md)；early/late 较 M1 −50.2%/−76.6%，early 仍慢于本轮基线 |
| [fork_compact 闭环优化](fork_compact/idax_firecracker_fork_compact_plan.md) | `early fork` 捕获加速、Firecracker Native BlockGC、破解小残余钉死的 DAX 感知后缀 Compaction 与 F1–F4 验证 | [实现与实验报告](fork_compact/experiment/report.md)；P3/F1–F4、密度对照及 Sphinx 复测完成，native 空间收敛；整体 PFN 与小幅内存回归仍有未达目标 |
| [rust_broker 零冷启动优化](rust_broker/idax_firecracker_rust_broker_plan.md) | 进程内 Rust Broker 消除 ~100–114 ms Python 冷启与驻留内存、合并 `native-serve-hybrid` + `--ready-fd`、VSOCK 共享截止时间重连与 B1–B3 验证 | [实现与实验报告](rust_broker/experiment/report.md)；37 项 Rust 单测与 P2/P3/C1–C3/B1–B3/B1-vsock 全过；Xarray early 追平反超 OBD、Sphinx late 反超 OBD、三仓库 PFN 净降 |
| [IDAX_kernel_check 新内核与实机冒烟验收](IDAX_kernel_check/idax_kernel_check_plan.md) | `guest_census_helper` 与 `6.19.9-idax-asb-guest` 精确偏移绑定、新版 `IDAX_sandbox`（含 `Static-DAX`）编译与物理机实机冒烟修复、去除 `evaluation/AgentSandboxBench/.git` 合并为子目录并干净推送至 `sandbox` | 已完成；[验收报告](IDAX_kernel_check/experiment/report.md) |
| [统一评测与采样](evaluation_setup/evaluation_setup_plan.md) | 两套独立构建、三种后端、v2 采样与回放 | [进度](evaluation_setup/progress_and_blockers.md) · [同宿主实测](evaluation_setup/same_host.md) · [配对数据](evaluation_setup/paired.csv) · [OverlayBD 退化排查](evaluation_setup/baseline_tuning.md)。Xarray 真实轨迹三方各复现 2/2，HF 与 C4 固定回复实机回归通过 |

当前实测见 [rust_broker 报告](rust_broker/experiment/report.md)，前序阶段见 [fork_compact 报告](fork_compact/experiment/report.md)与 [M1.5 报告](M1.5_fork/experiment/report.md)，移植基线见 [M1 报告](../docs/M1-report.md)。各阶段按目录保存计划、实验脚本和精简结果；构建目录、VM 磁盘、原始 runs 和日志留在本地，不进入 Git。
