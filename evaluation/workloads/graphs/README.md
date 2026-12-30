# 冻结图目录

**当前真实轨迹从 [rollout/](rollout/) 进入。** [采样序列与导出表](../trajectories/README.md)逐项对应来源、任务、批次和适用协议。在仓库根用 `evaluation/run.sh corpus verify` 检查当前输入。

| 图集 | 可用入口 |
| --- | --- |
| [C4 实采三图](rollout/c4/40N9xYUg/) | `corpus export c4`。BPO 主干在第 5、9 次工具后保存，另有四路同波 |
| [Maven 自然三图](rollout/maven/tdBcsxQa/frozen/) | `corpus export maven`。TVCache 原图八路没有公共前缀 |
| [Maven 准备阶段分叉](rollout/maven/tdBcsxQa/controlled/) | `corpus export maven-prefix`。原三策略系统对照使用这棵受控树 |
| [Maven 早晚分叉](rollout/maven/nZFxdK9O/controlled/) | `corpus export maven-stages`。此批次只计量 TVCache |

导出命令使用 `evaluation/run.sh` 前缀，并在末尾指定仓库外的新目录。图文件的原名在各批次内保留。跨批比较同时核对图摘要、调度和反馈协议。

## 历史输入

原入口 `evaluation/run.sh check` 核对历史图集。根目录的 [digests.csv](digests.csv) 只登记这一层的历史文件。早期 [agent](agent/)、[branch](branch/)、[branch-gpt](branch-gpt/)、[explore](explore/) 和 [sessions](sessions/) 的图与当前 rollout 分开保存，详见[历史回放](../../archive/workloads/README.md)。例如根目录的 [c4-bpo.json](c4-bpo.json) 与 [C4 实采 BPO](rollout/c4/40N9xYUg/frozen/c4-rollout-bpo.json) 是不同输入。
