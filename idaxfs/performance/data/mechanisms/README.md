# IDAX 机制结果

Git 保留结果摘要和复现脚本，逐次 JSON 证据保留在本地。
应用比较见[总体性能](../../../../docs/idaxfs/PERFORMANCE.md)，运行入口见[验证说明](../../../../docs/idaxfs/TESTING.md)。

| 机制 | 已测结果 |
| --- | --- |
| 范围查询 | 固定 100 个待交接文件，历史访问从 1,000 增至 10,000 时，查询为 4.236 / 1.901 ms |
| 紧凑窗口与短期 read | mmap 描述由 40 降至 0.5 MiB/VM；分散七 VM 的总 PFN 降低 13.97% |
| 增量共享 | 父＋三个 child，新建 32 MiB 后，PFN 从 1323.563 降至 1267.074 MiB；child 首扫从 626.007 降至 164.673 ms |
| 多代写入 | 每轮覆盖 64 KiB，第 8 / 32 代 checkpoint 为 25.429 / 27.761 ms，索引深度均为 3，各写入 9 个节点 |
| 验证 | 60 个正常样本、4 个 KASAN/lockdep 阶段和 28 项后端检查通过 |

这些机制组的样本数、对照配置与成本见[性能文档](../../../../docs/idaxfs/PERFORMANCE.md)。
本地证据文件为 `ranges-and-access.json`、`mapping-windows.json`、
`incremental-sharing.json`、`window-read-ablation.json`、`validation.json`
和 `matrix.json`。历史来源标识保留在本地 JSON 中。
