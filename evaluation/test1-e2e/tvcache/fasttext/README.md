# fastText · TVCache

[TVCache 汇总](../README.md) · [图结构](../../../workloads/graphs/tvcache/fasttext.json) · [实际命令](../../../workloads/trajectories/tvcache/fasttext.jsonl) · [验收](../ACCEPTANCE.md)

T2 分出 PaTR 的全量训练与量化路径。T16 分出 `b0p1` 的全量训练路径，另两路至 T21 共用同一候选，再分别复制并用概率输出或逐字节比对核验。四路均未通过任务终验，原始非零工具退出保留。四台独立复验和三个系统的整图回放均通过反馈核验。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
