# Incremental DAX

本项目实现一个独立文件系统，将初始镜像与 checkpoint 产生的只读层统一用于 DAX 共享。ext4 管理文件语义，Incremental DAX 管理分层索引、按页写时复制、私有写回和原文件封层。

- [文件系统入口](incremental-dax/README.md)
- [总体实现](incremental-dax/docs/ARCHITECTURE.md) · [主要改动](incremental-dax/docs/CHANGES.md)
- [测试方案](incremental-dax/docs/TESTING.md) · [与 OverlayBD 的性能、内存和 checkpoint 对比](incremental-dax/docs/RESULTS.md)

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
