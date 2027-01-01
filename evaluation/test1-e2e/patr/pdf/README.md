# PDF.js · PaTR

[PaTR 汇总](../README.md) · [图结构](../../../workloads/graphs/patr/pdf.json) · [实际命令](../../../workloads/trajectories/patr/pdf.jsonl) · [验收](../ACCEPTANCE.md)

沿原批 `TtCTxBmT` 的四路 BPO 续采。保留 `g0p1` T2 的字体定位、`g1p0` T24 的 CLI 基线和 `g2p2` T40 的加载标识修正。末代四路分别在 T57、T52、T67、T58 提交。新增回归通过项目测试，独立 API 和 CLI 终验未过。

冻结图 `ea326de2`。每系统执行 234 条工具，保存 3 次、恢复 12 次，剪枝和提交共 13 个终点，0 个通过。整组上限 32 GiB。负对照行号和管道差异见[验收](../ACCEPTANCE.md#pdfjs-源码修正与独立终验)。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
