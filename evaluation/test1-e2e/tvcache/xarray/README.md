# Xarray · TVCache

[TVCache 汇总](../README.md) · [图结构](../../../workloads/graphs/tvcache/xarray.json) · [实际命令](../../../workloads/trajectories/tvcache/xarray.jsonl) · [验收](../ACCEPTANCE.md)

沿用 `gtaDFicw`，自然树 `0ed2c81e`，补采一条早分叉。四条提交依次为 `s0`、PaTR 的 `g3p0`、BPO 的 `b0p1` 和 `b0p3`。路径长度 23、18、31、27，展开共 99 次工具调用，折叠后 66 次。

| 边界 | 真实状态与后继 |
| --- | --- |
| T2 | 已定位实现，尚未复现。补采分支先查测试，T4 复现异常，11 个回归用例由 7 个失败变为全部通过。其余三路先读 DataVariables |
| T8 | 复现负长度后，PaTR 路径深入索引实现，另两路执行基线测试 |
| T23 | 共享修订过的回归脚本，仍有 6 处失败。两条深分支分别先合并再移除坐标、先移除再合并坐标，均执行修复和回归 |

原 BPO 分支上的空测试耗时显示规则只在对应命令和原始反馈标识匹配时沿用。独立四路复验和三个系统整图回放均为 4/4，整组 12 GiB，均未触顶。I 首差及独立核验见[验收](../ACCEPTANCE.md)。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
