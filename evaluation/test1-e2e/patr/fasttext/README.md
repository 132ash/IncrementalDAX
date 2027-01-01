# fastText · PaTR

[PaTR 汇总](../README.md) · [图结构](../../../workloads/graphs/patr/fasttext.json) · [实际命令](../../../workloads/trajectories/patr/fasttext.jsonl) · [验收](../ACCEPTANCE.md)

四代比较点为 T2、T5、T6 和提交。父链为 `g0p0 → g1p1 → g2p1`，依次完成数据定位、训练量化与逐类复核。保留的量化模型为 74,164,180 字节，原始留出文本的本地准确率为 0.6151。13 个终点均未通过任务终验。`g1p2` 的训练命令实际使用 8 个 epoch，超过提示建议的 3 个，保留其成本和未交付结果。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
