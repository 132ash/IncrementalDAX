# 仍影响决策的对照证据

[目录维护与阶段合并验收](results/ACCEPTANCE.md)记录保留的复算输入、已撤下的历史材料和合并后的入口。

这些表来自不同构建和负载。比较只在同表、同图、相同等待与预算下进行。最新真实片段保存在 [handoff](../handoff/results/RESULTS.md)。这里保留解释选型、策略与回退的必要对照，原始回执不属于工作树。

| 范围 | 可核对的事实 | 数据 |
| --- | --- | --- |
| 任务筛选与完整图，opt17 | Django、Ruff 与 Matplotlib 试采，最终三张图的规模、摘要及访存观测 | [试采](sampling.csv) · [图规模](graphs.csv) · [页访问](page_totals.csv) |
| S / M / C 与单开关对照，opt18 | 按需映射、主动交接、压力和恢复成本。先按 `label / phase / wait / cap_gib` 分组 | [整图](pairs.csv) · [对照](comparisons.csv) · [交接](handoff.csv) · [物理共享](pfns.csv) · [私有写](writes.csv) |
| 登记和交接，opt19 受控图 | 区分 41 页覆盖诊断与 128 MiB 成本试验。四次创建合计相对 C 降 18.60%，比 M 高 13.98%。41 页全部仍写回，原地址保留 164 KiB 正文 | [完整成本](controls.csv) · [机制](mechanisms.csv) · [登记](overhead.csv) · [边界](edges.csv) |

[冻结图与镜像规范](../../evaluation/workloads/graphs/)按原始内容保留。图摘要与数据表连接，不按机器位置或 inode 跨实验拼接。早期 PATR 的术语、测试路径和新阶段使用的两次创建片段有差别。
