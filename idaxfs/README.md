# Incremental DAX

IDAX 面向从同一镜像或 checkpoint 派生的 Agent 沙箱。它让不可变文件正文在宿主物理内存中共享，修改继续使用各 VM 的普通文件缓存和私有 upper；新修改封存后，也可被父子沙箱共享。

当前实现使用 ext4、OverlayBD native 后端、共享只读块索引、紧凑映射窗口与短期 read 路径，并协调增量 checkpoint 和完整 VM 恢复。

| 入口 | 内容 |
| --- | --- |
| [设计文档](../docs/design/README.md) | 架构、具体技术、性能与取舍 |
| [总体性能](../docs/design/07-evaluation-results.md) | 最新 IDAX / OverlayBD 结果与机制证据 |
| [完整实验结果](performance/RESULTS.md) | 三任务 × 三策略 × 4/7 轨迹的全部数值 |
| [任务与策略](performance/WORKLOADS.md) | 每条轨迹的差别及 GRPO、BPO、TVCache 调度 |
| [构建](../docs/implementation/03-build-and-environment.md) / [验证](../docs/implementation/04-testing-and-verification.md) | 当前源码、产物与测试入口 |
| [性能复现](performance/TESTING.md) | 输入、指标边界、运行和复算 |
| [Git 发布内容](../docs/implementation/03-build-and-environment.md#4-仓库结构与发布规范git-1-mib-门禁) | 源码依赖、汇总数据清单与历史检查 |

最新 18 个场景中，IDAX 总内存下降 11.0%–42.9%，平均 restore 时延在 12 个分支场景下降 13.5%–35.9%。工具 CPU 增加 2.0%–15.9%；完整快照保存为 OverlayBD 的 0.90–1.09 倍。具体收益及成本见[独立文件系统的实验结果](../docs/design/07-evaluation-results.md#L192-L238)。

源码位于 `linux/`、`src/` 及配套 `vendor/agentenv/storage/`；全新 checkout 先按[依赖说明](dependencies/README.md)应用存储补丁。构建与固定实现放在 `build/`，运行盘放在 `runtime/`，原始测量和验证放在 `results/`。Git 保留 `performance/` 中的报告、图表与小型汇总；详细测量留在本地。当前功能文档已合并历史阶段中仍适用的设计与验证信息。
