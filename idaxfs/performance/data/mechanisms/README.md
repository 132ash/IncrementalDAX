# IDAX 机制结果

Git 保留结果摘要和复现脚本，逐次 JSON 证据保留在本地。
应用比较见[总体性能](../../../../docs/design/07-evaluation-results.md)，运行入口见[验证说明](../../../../docs/implementation/04-testing-and-verification.md)。

## 当前实现（Round 3）

| 机制 | Round 2 → 当前实现 | 测量方式 |
| --- | --- | --- |
| 交接期窗口策略 | Xarray/BPO handover 98.083→26.394 ms；完整 checkpoint 139.806→102.853 ms | 七条轨迹、每侧两轮 |
| K2 冷 read / mmap | read 389.248→397.366 ms；mmap 356.873→354.965 ms | 七 VM、两轮反向顺序 |
| K2 设备描述 | read 0；mmap 0.500 MiB/VM | 每个 VM 记录元数据，退出后注册页为 0 |
| K1 小型交接 | 三组 handover 增加 0.35–0.79 ms | 两次 QMP 策略切换，各组一次 |
| K3 多代写入 | 32 代；checkpoint 均值 25.738→27.032 ms，中位数 23.047→23.669 ms | 各一次，旧版本重放与 PFN 检查 |
| 验证 | 141 项性能脚本单测、68 项普通单测、29 项后端测试；四阶段 guest KASAN | 当前 `scoped` 实现 |

K1 三组完整数值如下，checkpoint 使用内部 `pause_ns`，包含冻结、封层和交接。

| 历史文件 | 待交接文件 | Round 2 checkpoint ms | 当前 checkpoint ms | Round 2 handover ms | 当前 handover ms |
| --- | --- | --- | --- | --- | --- |
| 1,000 | 100 | 67.002 | 68.683 | 8.087 | 8.437 |
| 10,000 | 100 | 51.648 | 53.183 | 5.851 | 6.596 |
| 10,000 | 1,000 | 175.970 | 185.676 | 16.261 | 17.055 |

当前 K3 的增量共享 PFN 为 **1269.328 MiB**，保留版本 PFN 为 **1272.598 MiB**；全部版本退出后注册页为 0。原始记录位于 `results/idax-round3/scoped-k2/`、`scoped-micro/` 和 `scoped-kasan/`；汇总见 [Round 3 报告](../../../improvement/round3/idax_round3_optimization_report.md)。

## 基础机制对照（2026-12-02）

| 机制 | 已测结果 |
| --- | --- |
| 范围查询 | 固定 100 个待交接文件，历史访问从 1,000 增至 10,000 时，查询为 4.236 / 1.901 ms |
| 紧凑窗口与短期 read | mmap 描述由 40 降至 0.5 MiB/VM；分散七 VM 的总 PFN 降低 13.97% |
| 增量共享 | 父＋三个 child，新建 32 MiB 后，PFN 从 1323.563 降至 1267.074 MiB；child 首扫从 626.007 降至 164.673 ms |
| 多代写入 | 每轮覆盖 64 KiB，第 8 / 32 代 checkpoint 为 25.429 / 27.761 ms，索引深度均为 3，各写入 9 个节点 |
| 验证 | 60 个正常样本、4 个 KASAN/lockdep 阶段和 28 项后端检查通过 |

这些机制组的样本数、对照配置与成本见[性能文档](../../../../docs/design/07-evaluation-results.md)。
本地证据文件为 `ranges-and-access.json`、`mapping-windows.json`、
`incremental-sharing.json`、`window-read-ablation.json`、`validation.json`
和 `matrix.json`。历史来源标识保留在本地 JSON 中。
