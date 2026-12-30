# 系统优化与实验记录

**运行新实验请从 [evaluation/test1-e2e](../evaluation/test1-e2e/README.md) 开始。** [Maven](../evaluation/test1-e2e/maven/README.md)和[C4](../evaluation/test1-e2e/c4/README.md)按任务隔离，遵循[目录约束](../evaluation/test1-e2e/AGENTS.md)。新 rollout 的[采样与回放规格](../evaluation/workloads/REPLAY.md#模型等待与单机规格)已统一。本目录保存系统优化依据、已确定的计划和历史验收。当前的 [Maven 分析](../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)、[重复文件页归因](../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md)、[公开表](../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/)和[下一步](../evaluation/test1-e2e/NEXT.md)在实验目录。

[构建与开关](STATUS.md) · [旧路径和只读计划](REFERENCES.md) · [目录合并验收](rollouts/results/ACCEPTANCE.md#目录合并验收) · [脚本整理验收](../evaluation/test1-e2e/ACCEPTANCE.md#脚本整理验收) · [验收模板](ACCEPTANCE_TEMPLATE.md)

[Maven 早晚分叉验收](../evaluation/test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)记录单独重建 TVCache 后的两轮换序对照、各切点 RAM 与重复文件页观测。后续实验沿用[通用判据](../evaluation/workloads/TVCACHE.md)。

## 四个目录分别看什么

| 目录 | 主要问题 | 先读哪份材料 |
| --- | --- | --- |
| [current](current/) | 如何采到完整的开放式轨迹，在同一张图上区分 RAM 镜像和分叉后文件页共享 | [采样设计](current/SAMPLING_DESIGN.md) · [系统对照设计](current/ADJUSTMENTS.md) · [C4 和 Maven 工程验证与早期失败](current/results/ACCEPTANCE.md) |
| [standard-kvm](standard-kvm/) | 如何在标准 KVM 上保存、恢复、交接文件页和回收旧 RAM | [已验证组合](standard-kvm/results/CURRENT.md) · [机制取舍](standard-kvm/results/EVIDENCE.md) · [索引交接](standard-kvm/results/indexed-handoff/ACCEPTANCE.md) |
| [agent-rollout](agent-rollout/) | 最早的五张 Agent 图能否在同一协议下重放，成本怎么拆分 | [原计划](agent-rollout/PLAN.md) · [单轮验收](agent-rollout/results/ACCEPTANCE.md) |
| [rollouts](rollouts/README.md) | 历史对照如何选任务、控制冷态、采集分支和验证共享 | [运行成本](rollouts/README.md#运行成本) · [受控采样](rollouts/README.md#受控采样) · [分叉后共享](rollouts/README.md#分叉后共享) · [早期开放式采样](rollouts/README.md#早期开放式采样) |

各批次的构建、策略、图和分母不同，沿用各自的验收表。

## 离线检查

从仓库根按需选择。公共采样和回放见[测试分工](../evaluation/workloads/README.md#测试分工)。历史阶段与归档的[精简验收](../evaluation/test1-e2e/ACCEPTANCE.md#离线回归精简验收)记录保留范围。

~~~bash
evaluation/run.sh e2e verify
evaluation/run.sh test
evaluation/run.sh check
evaluation/run.sh test history
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
~~~

完整私有回执复算见 [GPT 批次](rollouts/controlled/gpt/results/EVIDENCE.md)与 [Maven 三图](../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#复算清理与保留决定)。
