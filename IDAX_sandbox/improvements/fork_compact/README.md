# `fork_compact` 优化阶段（Early Fork + Native BlockGC + DAX 感知后缀 Compaction）

本目录保存 `IDAX_sandbox` 面向 FAST 论文收口的下一阶段设计与测试计划：

- [完整执行与测试计划](idax_firecracker_fork_compact_plan.md)：面向 Codex 的四阶段实施路线、开关规范、正确性铁证、F1–F4 实验设计与最终反馈报告模板。

### 目标一览
1. **压低 `early fork` 延迟**：精确拆解 `prepare_ns`（`handoff_ns` 与 `freeze_ns`），将 `broker.py` 逐 extent 串行 Unix Socket `prepare-source` 升级为批量+并行准备，优化 `bundle` 同步并实证评估 `freeze` 写回路径；
2. **接入生产级 Native BlockGC**：为 Firecracker / AgentENV 建立四类 GC Root 与退役 binding 自动 `release`，解决 E3 中活链无法回收无引用层的问题；
3. **破解“小残余钉死整块”与 256 槽位硬上限**：实现保护基础前缀的**低存活率 + 槽位预算双条件选择性后缀 Compaction** 与 Guest/VMM 侧 `drain_retired`，并量化剖析 DAX 共享与空间回收的 Tradeoff。

后续实验脚本、汇总 CSV、SVG 图表与精简结果将保存在本目录的 `experiment/` 子目录中（原始大日志留在被忽略的 `results/runs/`，不入 Git）。
