# Cython · PaTR

[PaTR 汇总](../README.md) · [图结构](../../../workloads/graphs/patr/cython.json) · [实际命令](../../../workloads/trajectories/patr/cython.jsonl) · [验收](../ACCEPTANCE.md)

从 T2、T32、T36 分别保存 `g0p0`、`g1p1`、`g2p2`。先核对离线依赖和源码树，再比较 NumPy 修复后重装及 18 项测试，最后核验源码与安装环境下扩展模块和行为。末代三路直接提交，一路继续修复到 T51。保留全部提交和剪枝。三系统统一登记整组 12 GiB。随机简化探针和 grep 首差的限定读法见[验收](../ACCEPTANCE.md#cython-采样与核验)。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
