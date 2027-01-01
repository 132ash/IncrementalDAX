# 端到端实验

[六题 BPO 结果](bpo/README.md) · [峰值与累计内存](bpo/RESULTS.md) · [分支与保存点](bpo/WORKLOADS.md) · [验收](bpo/ACCEPTANCE.md)

结果先分回放策略，再分任务。当前发布 [BPO](bpo/) 的六张图、三个系统共 18 份结果。AgentENV 整组上限 32 GiB，TrEnv-X 同栈代理与 IDAX 各 12 GiB。后续 TVCache 和 PaTR 分别使用 `tvcache/` 和 `patr/`，有数据时建目录。

| 用途 | 入口 |
| --- | --- |
| 查看六题的实际命令 | [轨迹](../workloads/trajectories/README.md) 与 [图结构](../workloads/graphs/README.md) |
| 检查已发布数据 | `evaluation/run.sh check` |
| 导出表格 | `evaluation/run.sh e2e asi-summary` 或 `evaluation/run.sh e2e asi-memory xarray` |
| 从实验机回执复算 | `sudo -n evaluation/run.sh e2e verify --raw` |
| 重新执行 | [制备](../setup/README.md) 与 [回放指引](../workloads/REPLAY.md#执行) |

[六题三图计划](SIX_TASKS_THREE_GRAPHS.md)列出接下来要补齐的 36 份 PaTR 和 TVCache 观测。结果按[目录约束](AGENTS.md)分策略和任务发布。
