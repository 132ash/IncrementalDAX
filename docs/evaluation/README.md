# Agent Rollout 评测与数据

[四组实测](results/FAIR-RESULTS.md)采用[公平性协议](../../evaluation/ablation/FAIR.md)。批次 `fair-1215` 复用 HF、C4 和 Xarray 的九张冻结图。每次四路回放前核验宿主镜像零驻留，四组统一 DAMON、页报告与根盘正文 Direct I/O。Static-DAX 和完整 IDAX 都采用存储封层与写时复制。

正式批次的报告和五份配套数据放在 [results/](results/)。分叉、权重与轨迹的独立分析放在 [analysis/](analysis/)。历史测量和选型过程存入 [archive/](archive/)。[任务选型](workloads.md)保留为各任务清单的引用入口。

[下一阶段优化计划](../direction/next_step.md) · [实验脚本与验收](../../evaluation/ablation/README.md)

| 需要查阅的内容 | 入口 |
| --- | --- |
| 整套系统、增量映射和主动交接、快照前额外清理 | [三项对照](results/FAIR-RESULTS.md#三项对照) · [两轮原值和均值](results/FAIR-RESULTS.md#两轮原值和均值) · [72 次测量](results/fair-metrics.csv) |
| 分叉时机、继承版本、访问重叠、重读和交接 | [切点定义](analysis/fork-behavior.md) · [96 个切点观测](results/fair-cuts.csv) |
| HF 的权重页、宿主峰值和 AgentENV 父路生命周期 | [内存分析](analysis/fork-behavior.md#hf-的内存收益和父路生命周期) · [24 个保存点](analysis/hf-memory.csv) |
| XFS reflink 对正文复制和缓存驻留的影响 | [对照分析](analysis/fork-behavior.md#xfs-reflink-能省掉哪一步) · [原始输出](analysis/hf-reflink.txt) |
| 版本、实际路径、页报告、DAMON 和根盘 Direct I/O | [构建清单](results/fair-builds.json) · [432 次 guest 核验](results/fair-guests.csv) · [384 次根盘核验](results/fair-storage.csv) |
| 实验和复查 | [执行步骤](../../evaluation/README.md#四组零驻留回放) · [验收说明](../../evaluation/ablation/README.md) · [本机重算](results/FAIR-RESULTS.md#复查和复现) |
| 离线输入的来历 | [轨迹采样](../../evaluation/workloads/README.md#如何采样) · [前缀选择](../../evaluation/rollout/README.md#四路离线前缀共享) · [冻结计划](../../evaluation/ablation/plan.csv) |
| 19 项任务的前缀和产物复用机会 | [静态调查](analysis/trace-opportunities.md) · [逐条记录](analysis/trace-opportunities.csv) |

## 历史测量

2026-12-14 的[自然缓存报告](archive/2026-12-14/RESULTS.md)和[36 行明细](archive/2026-12-14/metrics.csv)保留采样过程、前缀树和迁移后的 HF 单对排查。历史测量未计入本批。

## 研究记录

[前期调研](archive/planning/candidates.md)、[试跑](archive/planning/pilot.md)和[选型](workloads.md)记录候选任务及取舍。[早期论文评测方案](archive/planning/evaluation-guide.md)保留尚未实施的设想。当前实测范围仅为 Xarray、HF 推理和 C4 重分片各三种策略。

[历史实验设计](../design/06-evaluation-methodology.md)与[阶段结果](../design/07-evaluation-results.md)记录独立文件系统和早期同栈 Firecracker 实验。其基线、缓存条件和内存指标与本轮不同。
