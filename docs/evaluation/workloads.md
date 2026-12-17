# 工作负载入口

当前应用实验只选用 [Django 与 Ruff](../../evaluation/workloads/README.md)，采样和回放由 [evaluation/run.sh](../../evaluation/README.md) 统一调度。以下是与之分开的固定回归输入，供旧接口、PFN 共享和恢复正确性验证。任务目录保留对应的提交、镜像和终验条件。

| 回归场景 | 固定输入 |
| --- | --- |
| 单应用执行 | [Prettier #14400](../../moti/experiments/exp1-single-app-smoke/workloads/prettier-14400/) |
| 多轮代码修改 | [Prettier #6604](../../moti/experiments/exp2-multi-rounds/workloads/prettier-6604/) |
| 多代 fork 与释放 | [Prettier](../../moti/experiments/exp3-RL-fork/workloads/prettier-6604-rl-fork/task.json) · [Sphinx](../../moti/experiments/exp3-RL-fork/workloads/sphinx-7590-rl-fork/task.json) · [Xarray](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/task.json) |

[独立文件系统测试](../../idaxfs/performance/WORKLOADS.md)仍消费固定输入。这些轨迹的通过率和资源占用不用于估算当前两题的性能。
