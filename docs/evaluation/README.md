# IncrementalDAX Evaluation 文档总览

本目录沉淀 IncrementalDAX 面向顶会论文（USENIX FAST / OSDI / SOSP）的评估体系设计，涵盖**当前实验方法总结与差距审计**、**完整论文级 Evaluation 指导手册**，以及**候选真实 Agent Workload 调研数据库**。

---

## 目录导航

| 文档 | 核心内容 | 适用场景 |
| :--- | :--- | :--- |
| [**01-current-evaluation-summary.md**](./01-current-evaluation-summary.md) | 全面盘点 `moti/`、`idaxfs/`、`IDAX_sandbox/` 三阶段现有实验方法、公平控制协议与四维指标口径，并审计出面向 FAST 论文的 **6 大核心差距**。 | 快速掌握已测实验基础与当前待补齐短板 |
| [**02-evaluation-guide.md**](./02-evaluation-guide.md) | 吸收 **RASK (FAST '26)**、**AgileLog (SOSP '26)**、**TVCache** 与 **DeltaBox**（仅参考设置、不作 Baseline）的评估组织范式，给出 **4 类外部强隔离 Baseline + 2 类跨隔离锚点 + 3 类自身消融**、**分层 Workload 体系**、**5 种真实 Rollout 与四层 Trace 真实性方案**、**合并后的 §E.0–§E.5 实验蓝图**与**分阶段路线图**。 | 指导后续实验脚本研发、基准补齐与论文 §5 写作 |
| [**workloads.md**](./workloads.md) | 当前选型建议。汇总 20 项候选，结合 12 项实验记录推荐 8 项主实验，含两项检验 IDAX 局限的负载。 | 确定实验任务、分叉点和验收方式 |
| [初始调研](./workload.md) · [最新试跑记录](./new_workloads.md) | 原始 18 项任务的来源、轨迹和优先级，以及更新后的四类任务与 9 项 Firecracker 试跑结果。 | 追溯任务来源与初筛数据 |

---

当前执行方式见[统一评测入口](../../evaluation/rollout/README.md)。实测分为[无密钥实机验证](../../IDAX_sandbox/improvements/evaluation_setup/report.md)和 [DeepSeek 首轮试采](../../IDAX_sandbox/improvements/evaluation_setup/pilot.md)。下方保留论文选型背景，数据范围依各批次证据确定。

## 核心规划速览

1. **Baseline 分层选型（独立外部强隔离系统 + 参照锚点 + 自身消融清晰解耦，明确排除 DeltaBox）**：
   - **外部强隔离主对比**：`B1 Vanilla Firecracker Snapshot (E2B-style)`、`B2 AgentENV (OverlayBD / +DAMON / +KSM)`、`B3 VirtioFS-DAX + OverlayFS`、`B4 TrEnv-X`；
   - **跨隔离参照锚点**：`R1 Docker + OverlayFS`（共享内核内存下界虚线锚点）、`R2 gVisor`（可选，回应用户态内核/TTC）；
   - **自身机制消融（移入 §E.4）**：`A1 Static-DAX`、`A2 RAM-CoW-Only`、`A3 Full-Suffix Compaction`。
2. **Workload 选型与轨迹采样**
   - [统一任务库](../../evaluation/workloads/README.md)已按[整合计划](../../evaluation/workloads/INTEGRATION_PLAN.md)收录 3 项历史 SWE 任务、11 项 `AgentSandboxBench` 外部任务和 4 项调研任务。现已另接入 SQLite，共 19 项。dbt 仍为候选。
   - 当前选型见 [workloads.md](./workloads.md)。公开轨迹、历史回归和同策略在线采样分别建树，分支均须有真实轨迹依据。
3. **合并后的实验结构（§E.1 = 跨领域宏基准 × Rollout 切片）与四层 Trace 真实性方案**：
   - §E.1 通过 **8 任务自然 Rollout 主矩阵 + 2 锚点任务 × 4 Rollout 控制变量切片** 一次讲透任务与策略交互；
   - 辅以公开多轨迹库、Azure/BurstGPT 公开到达 Trace、Token 驱动 Think-Time 扫描与真连 LLM 在线 Sanity Check。

---

## 关联项目文档

- 历史实验设计与实测结果汇总：[第 6 章：实验设计](../design/06-evaluation-methodology.md) · [第 7 章：实验结果与深入分析](../design/07-evaluation-results.md)
- 论文写作映射蓝图：[05-paper-writing-blueprint.md](../vs-agentenv/05-paper-writing-blueprint.md)
- 新实验与新 Workload 代码接入教程：[05-extending-experiments.md](../implementation/05-extending-experiments.md)
