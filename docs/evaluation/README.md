# IncrementalDAX Evaluation 文档总览

[统一评测入口](../../evaluation/rollout/README.md)默认比较原版 AgentENV（A）和完整 IDAX（C）。仅替换内核的 B 暂缓测试。参见[设计与验收原则](../../IDAX_sandbox/improvements/evaluation_setup/evaluation_setup_plan.md)、[统一任务库](../../evaluation/workloads/README.md)和[历史实测与复查](../../IDAX_sandbox/improvements/evaluation_setup/report.md)。

---

## 目录导航

| 文档 | 核心内容 | 适用场景 |
| :--- | :--- | :--- |
| [实验方法与缺口](./01-current-evaluation-summary.md) | `moti/`、`idaxfs/` 和 `IDAX_sandbox/` 已有实验条件及指标范围 | 追溯历史数据 |
| [论文评测方案](./02-evaluation-guide.md) | 基线选型、工作负载、轨迹与实验设计。编号沿用当时的规划，当前后端和命令以统一评测入口为准 | 研究设计参考 |
| [**workloads.md**](./workloads.md) | 当前选型建议。汇总 20 项候选，结合 12 项实验记录推荐 8 项主实验，含两项检验 IDAX 局限的负载。 | 确定实验任务、分叉点和验收方式 |
| [初始调研](./workload.md) · [最新试跑记录](./new_workloads.md) | 原始 18 项任务的来源、轨迹和优先级，以及更新后的四类任务与 9 项 Firecracker 试跑结果。 | 追溯任务来源与初筛数据 |

---

## 关联项目文档

- 历史实验设计与实测结果汇总：[第 6 章：实验设计](../design/06-evaluation-methodology.md) · [第 7 章：实验结果与深入分析](../design/07-evaluation-results.md)
- 论文写作映射蓝图：[05-paper-writing-blueprint.md](../vs-agentenv/05-paper-writing-blueprint.md)
- 新实验与新 Workload 代码接入教程：[05-extending-experiments.md](../implementation/05-extending-experiments.md)
