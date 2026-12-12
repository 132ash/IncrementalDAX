# IDAX / AgentENV Firecracker 移植

[统一评测](../evaluation/rollout/README.md)默认比较原版 AgentENV（A）与完整 IDAX（C）。仅替换 guest 内核的 B 暂缓测试。两套构建共用[来源锁](config/sources.lock.json)，从仓库根目录运行 `bash IDAX_sandbox/scripts/build.sh --flavor all` 生成各自的清单。构建与运行见[操作手册](docs/runbook.md)，早期移植方案见 [M1 计划](../docs/sandbox/idax_firecracker_agentenv_m1_plan.md)。

最新实现默认使用进程内 Rust broker 和合并 native 启动，保留 `IDAX_BROKER_IMPL=python` 与 `IDAX_NATIVE_COMBINED_START=off` 对照开关。实现、完整基准及未达标项见 [Rust broker 报告](improvements/rust_broker/experiment/report.md)，构建和复现见 [实验说明](improvements/rust_broker/experiment/README.md)。

以下为历史 **M1.5** 结果，详见 [M1.5 完整报告](improvements/M1.5_fork/experiment/report.md)和[构建/运行说明](docs/runbook.md)，M1 基线保留在 [M1 报告](docs/M1-report.md)。
四路 fork 的新增 32 MiB 文件全部 8192 页共享同一宿主 PFN；snapshot 独立恢复、pause 恢复、页复用和三个故障边界均通过。

Xarray #6992 正式两轮对照中，early/late 三子 fork 中位数为 **1101.70 / 657.62 ms**，较 M1 降低 **50.2% / 76.6%**；相对本轮 OverlayBD 分别为 +32.8% / −19.6%。early 剩余差距主要来自 capture。IDAX 的 PFN 并集绝对值较 M1 更低，本轮相对基线节省 36.5%，文件缓存节省 67.8%；snapshot/save 快 46.9%/52.6%，工具 CPU 高 1.1%。两侧使用同一 Firecracker/6.19.9、O_DIRECT，pool/DAMON/KSM/GC 关闭。详见[原始样本与中位数](results/comparison.md)和[测量口径](docs/measurement.md)。

| 目录 | 内容 |
| --- | --- |
| `src/` | Firecracker 设备、guest helper、存储及集成源码 |
| `build/integrated/patches/` | 构建时导出的集成差异，供本地复查 |
| `config/` | 同栈 guest 内核与实验配置 |
| `scripts/` | 准备、构建、运行与测量入口 |
| `tests/` | 共享路径与捕获正确性验证 |
| `docs/` | 架构决策和运行说明 |
| `improvements/` | 各优化阶段的实现计划、实验及报告 |
| `results/` | 版本记录、验收与测量摘要 |
| `vendor/`, `build/`, `runtime/`, `results/runs/` | 本地生成的源码、制品、运行目录与记录 |

验收状态以实际运行记录为准；编译通过不能替代 PFN 共享、恢复或端到端验收。

旧 `--mode` 参数只供集成栈开发使用。M1 测试时物理宿主机缺少 KVM source-mapping 扩展，当时的正式结果来自专用带补丁的嵌套 host；被测沙箱全部为 Firecracker。M1 的接口与来源寿命设计见[架构说明](docs/architecture.md)。

M1.5 按[原计划](improvements/M1.5_fork/idax_firecracker_m1_5_fork_latency_plan.md)完成阶段观测、两项开关 A/B 与回归；实验脚本、时间线、结果和 M1 原始摘要保存在[独立实验目录](improvements/M1.5_fork/experiment/README.md)。
