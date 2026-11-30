# Incremental DAX

本项目面向 RL rollout 的 Agent sandbox，将初始镜像与 checkpoint 产生的只读文件页统一共享。当前 native 实现复用 ext4 文件语义、Linux 私有页/写回与 OverlayBD 持久层，Incremental DAX 管理来源清单、共享映射、封层和完整 VM 恢复。

- [文件系统入口](incremental-dax/README.md)
- [总体实现](incremental-dax/docs/ARCHITECTURE.md) · [主要改动](incremental-dax/docs/CHANGES.md)
- [测试方案](incremental-dax/docs/TESTING.md) · [性能与内存基线](incremental-dax/performance/RESULTS.md)
- [最新 checkpoint 优化结果](incremental-dax/improvement/20261129-checkpoint-latency/RESULTS.md) · [实验数据与历史归档](incremental-dax/performance/data/README.md)

```text
incremental-dax/        当前文件系统实现、测试、基准与分级文档
baselines/             AgentENV 和 TrEnv-X 子模块
motivation/            研究动机实验、固定工作负载与结果
docs/                  研究背景、基线部署和工作负载说明
```

## 研究动机实验

[研究动机](docs/moti/moti.md)通过真实代码修复任务的固定命令轨迹，比较块设备与共享文件层的执行和内存开销。

| 实验 | 工作负载与目的 |
| --- | --- |
| [单任务回放](motivation/experiments/exp1-single-app-smoke/README.md) | Prettier #14400，验证同轨迹执行及正确性 |
| [四轮保存与恢复](motivation/experiments/exp2-multi-rounds/README.md) | Prettier #6604，观察 checkpoint 后的访问 |
| [多分支轨迹](motivation/experiments/exp3-RL-fork/README.md) | Prettier、Xarray、Sphinx，比较不同调度中的共享内存 |

[基线说明](docs/baselines/README.md) · [部署](docs/deployment/README.md) · [工作负载](docs/workload/README.md) · [实验入口](motivation/experiments/README.md) · [动机实验结果](motivation/results/README.md)
