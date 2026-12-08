# IDAX / OverlayBD：真实 agent 性能对比

当前实现包含 Round 2 的独立来源准备和 Round 3 的交接期窗口策略，已测快照为 `build/idax-round3/scoped`。正常运行保持同步窗口预填，交接期间并行预读来源，子分支 restore 完成热范围准备。

最新结果覆盖 **7 条 rollout 的 Sphinx/GRPO、Xarray/GRPO、Xarray/BPO**：当前实现与 Round 2 对照各 12 个正常样本。Xarray/BPO 的交接由 **98.083 ms** 降至 **26.394 ms**，完整 checkpoint 由 **139.806 ms** 降至 **102.853 ms**。

2026-12-02 完整矩阵覆盖三个任务 × 三种策略 × 4 / 7 条 rollout，共 **18 个场景、72 个正常样本、36 个详细 I/O 样本**。各批次保留实现标识、配对值与原始路径，正式结果取每侧两轮中位数。

| 入口 | 内容 |
| --- | --- |
| [任务与策略](WORKLOADS.md) | 任务如何运行、七条轨迹的区别、GRPO / BPO / 并发 TVCache 的执行时序 |
| [结果](RESULTS.md) | 各场景数值、重复范围、restore 和资源比较 |
| [实验指南](TESTING.md) | 固定输入、运行配置、指标定义和复现步骤 |
| [数据](data/README.md) | 已发布汇总、图表及本地明细说明 |
| [脚本](scripts/README.md) | 运行、续跑和复算入口 |

当前原始记录位于 `results/idax-round3/scoped-{sphinx,xarray}/`，优化前对照位于同目录的 `baseline-*`；完整矩阵位于 `results/performance/20261202-agent-comparison/`。代码快照与原始记录保存在本地，Git 收录汇总表、图表和说明。
