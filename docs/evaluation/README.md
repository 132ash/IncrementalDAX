# IncrementalDAX Evaluation 文档总览

本目录沉淀 IncrementalDAX 面向顶会论文（USENIX FAST / OSDI / SOSP）的评估体系设计，涵盖**当前实验方法总结与差距审计**、**完整论文级 Evaluation 指导手册**，以及**候选真实 Agent Workload 调研数据库**。

---

## 目录导航

| 文档 | 核心内容 | 适用场景 |
| :--- | :--- | :--- |
| [**01-current-evaluation-summary.md**](./01-current-evaluation-summary.md) | 全面盘点 `moti/`、`idaxfs/`、`IDAX_sandbox/` 三阶段现有实验方法、公平控制协议与四维指标口径，并审计出面向 FAST 论文的 **6 大核心差距**。 | 快速掌握已测实验基础与当前待补齐短板 |
| [**02-evaluation-guide.md**](./02-evaluation-guide.md) | 吸收 **RASK (FAST '26)**、**AgileLog (SOSP '26)**、**TVCache** 与 **DeltaBox**（仅参考设置、不作 Baseline）的评估组织范式，给出完整的 **6 类 Baseline 矩阵**、**分层 Workload 体系**、**5 种真实 Rollout 模式**、**§E.0–§E.6 论文实验蓝图**、**图表规划**与**分阶段落地路线图**。 | 指导后续实验脚本研发、基准补齐与论文 §5 写作 |
| [**workload.md**](./workload.md) | 整理自前期调研的 **18 个真实 Agent 任务候选库**（3 项已集成 + 15 项新增，覆盖 Terminal-Bench 2.1、SWE-bench、EnvBench、RepoLaunch），含优先级、文件访问特征与原始轨迹链接。 | 新 Workload 选型、镜像准备与 Profiling 对照 |

---

## 核心规划速览

1. **Baseline 选型（严守同 MicroVM 隔离边界，明确排除 DeltaBox）**：
   - `B1 OverlayBD-Preserve`（主同栈基线）
   - `B2 OverlayBD-Reclaim`（`drop_caches` / 原生 `DAMON + Balloon`）
   - `B3 OverlayBD + KSM`（默认 / 激进扫描，终结“KSM 替代论”）
   - `B4 Static-DAX`（同栈仅共享基础层，精准量化“增量封层”的净收益）
   - `B5 RAM-CoW-Only`（不剥离文件缓存，回答“为什么不靠内存快照 CoW”）
   - `B6 Full-Suffix Compaction`（多代演化中对比 IDAX 选择性合并）
2. **Workload 选型（从 3 个 SWE 扩充至 8 项 Tier-1 主矩阵 + 3 项 Tier-2 专项 + 6 项微基准）**：
   - 覆盖 **SWE 代码修复**（`xarray`、`prettier`）、**大文件/大数据处理**（`large-scale-text-editing`、`reshard-c4-data`）、**运行期环境搭建与编译**（`apache__logging-log4j2`、`mozilla__pdf.js-20957`）、**ML 推理与训练**（`hf-model-inference`、`train-fasttext`），并辅以 `caffe-cifar-10`、`duckdb`、`count-dataset-tokens` 专项压力测试。
3. **真实 Rollout 方式（5 大递进范式）**：
   - **Mode 1**：GRPO / Best-of-N（区分 **1a Cold-Start** 与 **1b Setup-Prefix**）
   - **Mode 2**：BPO / Tree-GRPO（高不确定性语义切点、非对称多级树与异步完成回收）
   - **Mode 3**：Online TVCache（异步轨迹到达流 + 动态 TCG + 同步快照/异步派生 + LRU 缓存淘汰）
   - **Mode 4**：MCTS / Beam Search（深度 6–12 代迭代扩展、剪枝回收与祖先回溯）
   - **Mode 5**：Multi-Task Staggered Cluster Simulation（注入 2–15 s 真实 LLM **Think-Time** + 多任务混部 + 固定内存墙饱和密度压测）

---

## 关联项目文档

- 历史实验设计与实测结果汇总：[第 6 章：实验设计](../design/06-evaluation-methodology.md) · [第 7 章：实验结果与深入分析](../design/07-evaluation-results.md)
- 论文写作映射蓝图：[05-paper-writing-blueprint.md](../vs-agentenv/05-paper-writing-blueprint.md)
- 新实验与新 Workload 代码接入教程：[05-extending-experiments.md](../implementation/05-extending-experiments.md)
