# 性能实验

最新实现与 OverlayBD 的比较见 [checkpoint 优化结果](../improvement/20261129-checkpoint-latency/RESULTS.md)：P0–P5 已完成，收益目标达到，无退化验收未全部通过。此前内存与启动优化的比较保留在[基线总结](RESULTS.md)，按版本和批次单独阅读。

| 入口 | 内容 |
| --- | --- |
| [最新 checkpoint 结果](../improvement/20261129-checkpoint-latency/RESULTS.md) | 连续工具轮、最终 fanout、恢复、读写回归和验收未达项 |
| [RESULTS.md](RESULTS.md) | checkpoint 优化前的内存、启动、读路径基线 |
| [CONFIGURATIONS.md](CONFIGURATIONS.md) | 机器、虚拟化层次、输入、冷态和统计方法 |
| [TESTING.md](TESTING.md) | 当前 S1 运行、旧版本回归、数据重算 |
| [PLAN.md](PLAN.md) | 最新对照补测、增量共享贡献和真实场景验证 |
| [data/README.md](data/README.md) | 精简测量、保留范围和重算验证 |
| [scripts/README.md](scripts/README.md) | 测试、观察和统计脚本 |

S/M 基线汇总由原始样本重新计算，保存为 [comparison-20261129.json](data/comparison-20261129.json) 和 [CSV](data/comparison-20261129.csv)。最新 C1 见[最终轨迹统计](data/20261129-checkpoint-latency/final-confirmation-summary/summary.json)。每项保留同轮两侧数值、样本路径、中位数、范围及配对比值。

系统设计、构建和功能检查见 [docs](../docs/README.md)。新实验先输出到 `results/`；最终样本集中在 `data/`，中间试跑与旧阶段归档已删除，保留范围见[数据索引](data/README.md)。
