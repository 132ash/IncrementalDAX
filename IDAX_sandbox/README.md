# IDAX / AgentENV Firecracker 移植

执行依据：[Milestone 1 计划](../docs/sandbox/idax_firecracker_agentenv_m1_plan.md)。
工作区独立保存移植实现，不覆盖 `idaxfs` 和 `baselines/AgentENV` 的现有改动。

**P0–P4 已通过。** 入口是[完整反馈报告](docs/M1-report.md)和[构建/运行说明](docs/runbook.md)。
四路 fork 的新增 32 MiB 文件全部 8192 页共享同一宿主 PFN；snapshot 独立恢复、pause 恢复、页复用和三个故障边界均通过。

Xarray #6992 两轮对照中，IDAX 的物理 PFN 并集采样最大值中位数降低 37.4%、文件缓存并集降低 67.6%、cgroup 峰值降低 33.5%。三子 fork 就绪变慢至基线的 2.66×/3.41×；工具 CPU 基本持平。两侧使用同一 Firecracker/6.19.9、O_DIRECT，pool/DAMON/KSM 关闭。详见[原始样本与中位数](results/comparison.md)和[测量口径](docs/measurement.md)。

| 目录 | 内容 |
| --- | --- |
| `src/` | Firecracker 设备、guest helper、存储及集成源码 |
| `patches/` | 对固定上游工作树的集成补丁 |
| `config/` | 同栈 guest 内核与实验配置 |
| `scripts/` | 准备、构建、运行与测量入口 |
| `tests/` | 共享路径与捕获正确性验证 |
| `docs/` | 架构决策和运行说明 |
| `results/` | 版本记录、验收与测量摘要 |
| `vendor/`, `build/`, `runtime/`, `results/runs/` | 本地生成产物，不进入 Git |

验收状态以实际运行记录为准；编译通过不能替代 PFN 共享、恢复或端到端验收。

默认 `storage_mode=overlaybd` 保留原路径，生成 `--mode idax` 配置启用新路径。当前物理宿主机缺少 KVM source-mapping 扩展，因此正式结果来自专用带补丁的嵌套 host；被测沙箱全部为 Firecracker。M1 的接口与来源寿命设计见[架构说明](docs/architecture.md)。

下一阶段：[M1.5 fork 恢复就绪时延优化计划](improvements/M1.5_fork/idax_firecracker_m1_5_fork_latency_plan.md)。该计划随 M1 基线保存，尚未实施。
