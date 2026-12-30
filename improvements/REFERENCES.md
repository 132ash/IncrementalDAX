# 历史材料与只读计划

## 一级目录合并

2026-12-30 将十三个阶段目录整理为四个实体目录。当前设计在 [current](current/)，早期五图计划与验收在 [agent-rollout](agent-rollout/)，系统优化在 [standard-kvm](standard-kvm/)，历史实验按问题在 [rollouts](rollouts/README.md) 中查找。[迁移验收](rollouts/results/ACCEPTANCE.md#目录合并验收)记录了校验方法与未覆盖项。

| 原位置 | 当前位置 |
| --- | --- |
| `indexed-handoff/` | [结果](standard-kvm/results/indexed-handoff/ACCEPTANCE.md) · [核账](standard-kvm/scripts/indexed_audit.py) · [归还计数](standard-kvm/scripts/indexed_release.py) · [位图测试](standard-kvm/tests/test_bitmap.py) · [核账测试](standard-kvm/tests/test_indexed_audit.py) |
| `readiness/`、`stream/`、`latency/` | [rollouts/runtime](rollouts/runtime/) · [共用测试目录](rollouts/runtime/tests/) |
| `llm/`、`branching/`、`gpt/` | [rollouts/controlled](rollouts/controlled/) · [共用测试目录](rollouts/controlled/tests/) |
| `refill/`、`delivery/` | [rollouts/sharing](rollouts/sharing/) · [共用测试目录](rollouts/sharing/tests/) |

上表左列仅供查找历史名称。按用户授权，[五系统设计](../evaluation/docs/README.md)、[五图计划](agent-rollout/PLAN.md)、[采样设计](current/SAMPLING_DESIGN.md)和[系统对照](current/ADJUSTMENTS.md)已直接引用现行路径。旧入口已移除。各主题的回归测试集中在对应的 tests 目录。

## 实验入口迁移

- [主实验](../evaluation/test1-e2e/README.md)接收原 `current/results/maven-three/` 的[公开表](../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/)与[对应验收](../evaluation/test1-e2e/ACCEPTANCE.md)。[后续方向](../evaluation/test1-e2e/NEXT.md)和新批次记录在 evaluation 中维护。
- `rollouts/scripts/` 和 `current/scripts/` 中的共用工具进入 [workloads/common](../evaluation/workloads/common/)、[任务目录](../evaluation/workloads/tasks/)、[checkpoint/rollout](../evaluation/checkpoint/rollout/)和 [setup/experiment](../evaluation/setup/experiment/)。相应测试随实现移动。操作说明见[采样与构图](../evaluation/workloads/SAMPLING.md)、[回放](../evaluation/workloads/REPLAY.md)和[逐页观测](../evaluation/checkpoint/rollout/OBSERVATIONS.md)。
- [历史实验](../evaluation/archive/README.md)按工作负载、诊断和安装分开。历史锁定计划的引用按下方[只读计划](#只读计划)查找。

[本轮工作](current/results/ACCEPTANCE.md) · [受控 GPT 讨论](rollouts/controlled/gpt/README.md) · [保留的结果](README.md) · [生效开关](STATUS.md)

## 早期清理

清理前的完整树保留在 `fc7d9fe3`。需要旧版指导、原始批次表或一次性工具时，在该提交下按原路径读取。已锁定计划及其路径映射不变。

| 原阶段或文件 | 仍有效的内容 |
| --- | --- |
| `workload-matrix`、`hpdc27` | [早期选型和缓存读回](../evaluation/docs/workloads.md#单轮选型)、[五图机制复核](agent-rollout/results/ACCEPTANCE.md#五图机制复核) |
| `cache-reuse`、`indexed-handoff/results/first/` | [交接、热度与全量重读反例](standard-kvm/results/indexed-handoff/ACCEPTANCE.md#缓存热度与归还)、[发布核算](standard-kvm/scripts/indexed_release.py) |
| `firstread`、`tail` | [首读与冷态取舍](rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)、[计量](rollouts/runtime/readiness/scripts/firstread.py)、[冷态监控](rollouts/runtime/readiness/scripts/cold.py)、[诊断](rollouts/runtime/readiness/scripts/probe.py)、[回归](rollouts/runtime/tests/) |
| `repository-cleanup`、五图绘图和旧复算指引 | [五图复算](agent-rollout/results/ACCEPTANCE.md#复算五图)、[基线复算](standard-kvm/results/BASELINE.md#基线复算)、[统一工具](../evaluation/README.md) |

~~~bash
git ls-tree -r --name-only fc7d9fe3 -- improvements/
git show fc7d9fe3:improvements/REFERENCES.md
git show fc7d9fe3:improvements/workload-matrix/results/pairs.csv
~~~

## 只读计划

以下五份历史原文随目录合并，SHA-256 不变。原文按制定时的目录写相对链接，迁移后的目标以本表和[只读清单](plan_paths.json)为准。旧链接需要在原提交中打开。当前运行指引及新的测试方案使用现行路径。

| 原路径 | 保留原文 | 当前参考 |
| --- | --- | --- |
| `late-block-binding/PLAN.md` | [延迟块绑定](standard-kvm/LATE_BLOCK_BINDING.md) | [普通写回基线](standard-kvm/results/EVIDENCE.md#普通写回与块绑定)、[ext4 边界](standard-kvm/results/EXT4.md)、[目标页](standard-kvm/results/evidence/ownership_targets.csv) |
| `page-cache-ownership/README.md` | [原页交接](standard-kvm/OWNERSHIP.md) | [交接证据](standard-kvm/results/EVIDENCE.md#保存与交接)、[片段裁剪](../evaluation/checkpoint/run.py)、[修改](standard-kvm/results/evidence/behavior_branches.csv)与[后继读取](standard-kvm/results/evidence/behavior_rereads.csv) |
| `performance/README.md` | [早期工作集](standard-kvm/PERFORMANCE.md) | [任务与冻结图](../evaluation/workloads/README.md)、[公共执行器](../evaluation/workloads/runner/README.md)、[早期选型](standard-kvm/results/EVIDENCE.md#历史选型) |
| `evaluation/optimization/README.md` | [长程实验计划](standard-kvm/plans/README.md) | [五系统主实验](../evaluation/docs/README.md)、[八任务采样](../evaluation/docs/agent.md) |
| `evaluation/optimization/opt19/NEXT_PLAN.md` | [opt19 后续计划](standard-kvm/plans/NEXT_PLAN.md) | [检查点诊断](../evaluation/checkpoint/README.md#如何定位保存和恢复中的开销)、[写入索引与定向归还](standard-kvm/results/indexed-handoff/ACCEPTANCE.md) |

[布局检查](../idaxfs/scripts/check_layout.py)核对摘要、原始基准目录和重定位目标。原 `evaluation/optimization/` 的两份计划按用户的专项授权归档，迁移前版本可从 `ba5f5826` 读取。归档后仍保留原文与摘要锁。仓库内其他已定计划保持原位。

## 历史派生文件与验证夹具

`ba5f5826` 保留五图内存曲线、早期夹具与资源准备包装。当前入口为 [prepare.py](../IDAX_sandbox/scripts/prepare.py)。历史汇总见[标准 KVM](standard-kvm/results/comparison.csv)和[同栈验证](../IDAX_sandbox/results/paper_eval_summary.csv)。

## 已结束的计划

已在上轮移出的 `file-lifecycle`、`version-reclamation`、`shale-comparison`、`unpatched-host`、`post-fork-sharing`、`history-reuse` 和 `standard-kvm` 的旧计划用 `08c506f9` 回查。换核前后的逐次表、分段计时和清单用 `9838113c` 回查。更早的评测工具可从 `9ff7608a` 读取。未提交的私有回执仅保留于各自批次。

~~~bash
git show 08c506f9:improvements/standard-kvm/OPTIMIZATION.md
git show 9838113c:improvements/standard-kvm/results/sprint/measurements.csv
git show 9838113c:improvements/unpatched-host/results/ept.csv
~~~
