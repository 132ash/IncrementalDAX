# IDAX / OverlayBD：真实 agent 性能对比

在 Prettier #6604、Sphinx #7590、Xarray #6992 三个真实任务上，对比 GRPO、BPO、并发 TVCache，以及 **4 / 7 条 rollout**，共 18 个场景。

比较工具耗时、checkpoint、**沙箱 restore 时延**、内存、page cache、工具 CPU 和文件 I/O。18 个场景已全部完成：72 个正常样本、36 个详细 I/O 样本。每个场景执行两对相反顺序的正常样本，文件 I/O 使用独立配对回放。测试对象统一称为 **IDAX / OverlayBD**。

| 入口 | 内容 |
| --- | --- |
| [任务与策略](WORKLOADS.md) | 任务如何运行、七条轨迹的区别、GRPO / BPO / 并发 TVCache 的执行时序 |
| [结果](RESULTS.md) | 各场景数值、重复范围、restore 和资源比较 |
| [实验指南](TESTING.md) | 固定输入、运行配置、指标定义和复现步骤 |
| [数据](data/README.md) | 已发布汇总、图表及本地明细说明 |
| [脚本](scripts/README.md) | 运行、续跑和复算入口 |

原始记录位于本地 `results/performance/20261202-agent-comparison/`，IDAX 测量实现位于 `build/agent-performance/idax/`。这两类产物不进入 Git；运行与复算方法见[实验指南](TESTING.md)。
