# Maven · TVCache

[TVCache 汇总](../README.md) · [图结构](../../../workloads/graphs/tvcache/maven.json) · [实际命令](../../../workloads/trajectories/tvcache/maven.jsonl) · [验收](../ACCEPTANCE.md)

九条完整提交路径里，PaTR 与 BPO 第一条工具就不同。以 BPO 的 `b0p0`、`b1p1`、主干 `trunk2` 和从主干 T34 原样重建后补采的 `s0` 构成自然树。T5 已就绪 JDK，T10 首次构建，T17 已编译 API 和 Core，T34 两种日志级别实跑正确。两路 T35 分别写入不同的交付脚本，补采一路用独立临时目录和资源目录。四路长度为 29、29、37、38。三份快照保留到四路恢复，并发编译和脚本重建统一按整组 32 GiB 登记。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
