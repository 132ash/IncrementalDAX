# PDF.js · TVCache

[TVCache 汇总](../README.md) · [图结构](../../../workloads/graphs/tvcache/pdf.json) · [实际命令](../../../workloads/trajectories/tvcache/pdf.jsonl) · [验收](../ACCEPTANCE.md)

自然树 `32093a4f`。早分叉来自 BPO 原始 T7 的补采，另外三条路径依次为 `b0p1`、`trunk2`、`b1p1`。T63 在源码修正后分开，T69 后分别新增单测或回退重做。四路长度 87、89、74、76，原始共 326 条工具，折叠后 187 条。

每系统保存 3 次、恢复 6 次，整组上限 32 GiB。仅 `trunk2` 通过独立终验。四路复验和 Jasmine 日志核对见[验收](../ACCEPTANCE.md#pdfjs-四路来源与显示核对)。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
