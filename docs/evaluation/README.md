# Agent Rollout 评测与数据

[九个场景的结果](RESULTS.md)和[36 次逐次数据](metrics.csv)记录 2026-12-14 的四路实验。先在 AgentENV 录制，再把同一张冻结图交替放到 AgentENV 和 IDAX 上执行。24 条真实轨迹均通过指定终验。144 路重放终验均通过，私有工具的反馈差异单独列在报告内。

| 需要查阅的内容 | 入口 |
| --- | --- |
| 准备宿主、任务镜像、冻结轨迹和发起回放 | [实验步骤](../../evaluation/README.md) · [统一脚本](../../evaluation/run.sh) |
| EPCC 登录、`EPCC_API_KEY` 和采样检查 | [如何采样](../../evaluation/workloads/README.md#如何采样) |
| GRPO 历史前缀、单切点 BPO、离线 TVCache | [选择规则与共享条件](../../evaluation/rollout/README.md#四路离线前缀共享) |
| 上游基线、共同宿主、计时与内存口径 | [测量范围](RESULTS.md#测量范围) · [宿主监控](../../evaluation/AgentSandboxBench/README.md) |
| 本机重算 CSV 或重放历史批次 | [复查和复现](RESULTS.md#复查和复现) |

## 研究记录

[前期调研](workload.md)、[试跑](new_workloads.md)和[选型](workloads.md)记录候选任务及取舍。[早期论文评测方案](02-evaluation-guide.md)保留尚未实施的设想。当前实测范围仅为 Xarray、HF 推理和 C4 重分片各三种策略。

[历史实验设计](../design/06-evaluation-methodology.md)与[阶段结果](../design/07-evaluation-results.md)记录独立文件系统和早期同栈 Firecracker 实验。其基线、缓存条件和内存指标与本轮不同。
