# Cython · TVCache

[TVCache 汇总](../README.md) · [图结构](../../../workloads/graphs/tvcache/cython.json) · [实际命令](../../../workloads/trajectories/tvcache/cython.jsonl) · [验收](../ACCEPTANCE.md)

原两图 T1 的目录时间不同，PaTR 的三个末代直接提交，T36 仅一条直接工具后继。无法从已退出的旧 VM 重建一条同原始反馈的分叉链。因此从根补一条，保留其真实快照并恢复三路，按 `s3`、`s2`、`s0`、`s1` 选择长度 39、35、47、35 的自然路径。T1 首次定位，T8 首次构建，T16 后改用不同诊断和补丁，T29 继承已重装的兼容修订并分别运行两种验证流程。三系统按整组 12 GiB 回放。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)
