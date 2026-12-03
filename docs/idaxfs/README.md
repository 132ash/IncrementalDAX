# IDAX 设计与实现

更新：2026-12-03。

IDAX 为从同一镜像或 checkpoint 派生的 Agent 沙箱共享不可变文件内容。多个 VM 读取同一封存来源时使用相同的宿主物理页；修改进入各 VM 的普通文件缓存和私有写层。checkpoint 原位封存修改，新版本继续参与共享。

当前实现由 **ext4 文件语义、共享只读块索引、按需来源映射、私有写入、增量 checkpoint 和完整 VM 恢复**组成。共享块索引在 guest 实际访问时查询；启动关联根和来源表，发布文件记录数为 0。运行配置见 [功能开关](../../idaxfs/linux/qemu/lightweight-features.json)。

最新 IDAX / OverlayBD 比较覆盖三项真实任务、三种策略及 4 / 7 条轨迹，共 18 个场景。总内存下降 **11.0%–42.9%**，文件缓存物理并集下降 **51.1%–79.7%**；12 个分支场景的平均 restore 时延下降 **13.5%–35.9%**。工具 CPU 增加 **2.0%–15.9%**，完整快照保存耗时为 OverlayBD 的 **0.90–1.09 倍**。配置、绝对值及样本数见[总体性能](PERFORMANCE.md)。

## 阅读顺序

| 文档 | 内容 |
| --- | --- |
| [总体架构](ARCHITECTURE.md) | 组件分工、地址关系、读写与保存恢复的数据流 |
| [文件访问](FILE-ACCESS.md) | read、mmap、紧凑窗口、首次写入、尾页和持久化 |
| [共享块索引](SOURCE-CATALOG.md) | 来源定位、按需解析、增量根、范围查询和回收 |
| [Checkpoint 与 restore](NATIVE-CHECKPOINT.md) | 保存顺序、缓存交接、完整快照及恢复计时 |
| [内存与 I/O](MEMORY-IO-ANALYSIS.md) | 物理页去重、额外元数据、来源预读和测量方法 |
| [总体性能](PERFORMANCE.md) | 最新应用结果与关键机制实验 |
| [设计取舍](TRADEOFFS.md) | 共享收益的条件、CPU 和暂停成本、适用边界 |
| [构建](BUILD.md) / [验证](TESTING.md) | 当前源码、产物、功能测试和实验复现 |

[任务与策略](../../idaxfs/performance/WORKLOADS.md)说明每条 Agent 轨迹的内容及 GRPO、BPO、TVCache 的执行方式。[完整性能结果](../../idaxfs/performance/RESULTS.md)提供全部场景，[实验指南](../../idaxfs/performance/TESTING.md)定义计时与资源口径，[数据索引](../../idaxfs/performance/data/README.md)连接 CSV 和原始记录。
