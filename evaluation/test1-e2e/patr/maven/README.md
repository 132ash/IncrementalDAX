# Maven · PaTR

[PaTR 汇总](../README.md) · [图结构](../../../workloads/graphs/patr/maven.json) · [实际命令](../../../workloads/trajectories/patr/maven.jsonl) · [验收](../ACCEPTANCE.md)

四代从 T2、T5、T17 分别选 `g0p2`、`g1p3`、`g2p0`。在已核实的 JDK 与离线仓库上，四路并行尝试构建。T15 一路完成 API 和 Core 编译，随后核对 234、1,213 个目标类。末代继承编译结果，四路提交均通过，九条剪枝同样计入终验。并发解包、编译和重建使 12 GiB 余量难以确定，三系统统一登记整组 32 GiB。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
