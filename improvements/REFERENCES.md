# 旧路径和原文

[真实任务测试](agent-rollout/PLAN.md)单独保留。已完成的阶段合并到 `standard-kvm/`，当前入口见[阶段索引](README.md)。从仓库根按旧路径读取合并前的计划、报告和表格。

~~~bash
git ls-tree -r --name-only 74da178f -- improvements/
git show 74da178f:improvements/version-reclamation/results/ACCEPTANCE.md
git show 74da178f:improvements/evidence/results/ACCEPTANCE.md
~~~

## 路径对照

| 原目录或入口 | 当前位置 |
| --- | --- |
| `handoff/scripts/behavior.py`、`page-cache-ownership/scripts/analyze.py` | [行为分析](../evaluation/checkpoint/behavior.py)和[所有权报告](../evaluation/checkpoint/ownership_report.py)，仍用 `evaluation/run.sh behavior` 和 `ownership-report` |
| `evidence/graphs.csv`、`file-lifecycle/results/graph.csv`、Xarray 测试内的常量 | [五图摘要](../evaluation/workloads/graphs/digests.csv)，由[入口测试](../evaluation/workloads/tests/test_entrypoint.py)独立对照 |
| `standard-kvm/results/{lifecycle,parent}/recompute.py` | [恢复与冻结](standard-kvm/scripts/lifecycle.py)、[父机等待](standard-kvm/scripts/parent.py)和[计时核算](standard-kvm/scripts/file_costs.py)。原批次锁仍保留当时的文件名 |
| `unpatched-host` | [宿主对照](standard-kvm/scripts/host_report.py)、[配对配置](standard-kvm/scripts/paired.py)、[宿主能力](../evaluation/setup/kvm_probe.py)和[调用追踪](../evaluation/checkpoint/probes/kvm_trace.py) |
| `file-lifecycle`、`version-reclamation` | [保留根](../evaluation/workloads/runner/retained.py)、[文件写入](../evaluation/checkpoint/edges.py)、[布局](../evaluation/checkpoint/layout.py)、[回收核账](standard-kvm/scripts/account.py) |
| `post-fork-sharing`、`history-reuse`、`late-block-binding` | [同父分支](../evaluation/checkpoint/branch_report.py)、[写入者](../evaluation/checkpoint/writer_report.py)、[写回时序](standard-kvm/scripts/writeback.py)、[普通写回基线](standard-kvm/scripts/history.py) |
| `standard-kvm/scripts/measure.py`、`grouping.py` | [封层内容](../evaluation/checkpoint/content_report.py)和[布局分组](../evaluation/checkpoint/grouping.py)。六个[离线命令](../evaluation/checkpoint/README.md#离线复算)通过 `evaluation/run.sh` 调用 |
| `evaluation/file_io/` | [文件与 pmem 诊断](../evaluation/checkpoint/files/README.md)，仍用 `file-build`、`file-io`、`file-pmem` |
| `agent-rollout/scripts/report.py` 中的逐波计算 | [计时与内存积分](../evaluation/workloads/runner/waves.py)和[通用测试](../evaluation/workloads/tests/test_waves.py)。批次审计和出表仍在[原阶段](agent-rollout/results/REPRODUCE.md) |
| `shale-comparison` | [文件诊断](standard-kvm/scripts/file_io.py)与[应用分支核算](standard-kvm/scripts/file_workloads.py) |
| 旧阶段的 `tests/`、`results/` | [阶段回归](standard-kvm/tests/)、[检查点回归](../evaluation/checkpoint/tests/)和[工作负载回归](../evaluation/workloads/tests/)、[结论与复算](standard-kvm/results/EVIDENCE.md)、[共用证据](standard-kvm/results/evidence/) |

旧一次性驱动、无现行调用方的原型、图表和展开报告保留在历史提交。若要按旧命令完整复核，用对应版本的独立工作树，避免混用旧批次脚本和当前代码。

本轮清理前的文件可用 `git show 59ddc6f7:仓库内路径` 回查，包括 `evaluation/shale/` 的原型、`AgentSandboxBench` 的旧校准器与补丁、`docs/vs-agentenv/` 的图文及旧设计分稿。现在使用[论文主线](../docs/design/08-paper-narrative.md)、[源码差异](../docs/implementation/01-codebase-guide.md#与原生-agentenv-的差异)和[历史回归输入](../docs/evaluation/README.md#历史回归输入)。本轮迁移范围见[整理验收](repository-cleanup/results/ACCEPTANCE.md)。

## 只读计划

以下五份历史原文随目录合并，SHA-256 不变。原文按制定时的目录写相对链接，迁移后的目标以本表和[只读清单](plan_paths.json)为准。旧链接需要在原提交中打开。当前运行指引及新的测试方案使用现行路径。

| 原路径 | 保留原文 | 当前参考 |
| --- | --- | --- |
| `late-block-binding/PLAN.md` | [延迟块绑定](standard-kvm/LATE_BLOCK_BINDING.md) | [普通写回基线](standard-kvm/results/EVIDENCE.md#普通写回与块绑定)、[ext4 边界](standard-kvm/results/EXT4.md)、[目标页](standard-kvm/results/evidence/ownership_targets.csv) |
| `page-cache-ownership/README.md` | [原页交接](standard-kvm/OWNERSHIP.md) | [交接证据](standard-kvm/results/EVIDENCE.md#保存与交接)、[片段裁剪](../evaluation/checkpoint/run.py)、[修改](standard-kvm/results/evidence/behavior_branches.csv)与[后继读取](standard-kvm/results/evidence/behavior_rereads.csv) |
| `performance/README.md` | [早期工作集](standard-kvm/PERFORMANCE.md) | [任务与冻结图](../evaluation/workloads/README.md)、[公共执行器](../evaluation/workloads/runner/README.md)、[早期选型](standard-kvm/results/EVIDENCE.md#历史选型) |
| `evaluation/optimization/README.md` | [长程实验计划](standard-kvm/plans/README.md) | [五系统主实验](../evaluation/docs/README.md)、[八任务采样](../evaluation/docs/agent.md) |
| `evaluation/optimization/opt19/NEXT_PLAN.md` | [opt19 后续计划](standard-kvm/plans/NEXT_PLAN.md) | [检查点诊断](../evaluation/checkpoint/README.md#如何定位保存和恢复中的开销)、[写入索引与定向归还](indexed-handoff/results/ACCEPTANCE.md) |

[布局检查](../idaxfs/scripts/check_layout.py)核对摘要、原始基准目录和重定位目标。原 `evaluation/optimization/` 的两份计划按用户的专项授权归档，迁移前版本可从 `ba5f5826` 读取。归档后仍保留原文与摘要锁。仓库内其他已定计划保持原位。

## 历史派生文件与验证夹具

`ba5f5826` 保留了[早期五图的可重绘图片](agent-rollout/results/REPRODUCE.md#重绘内存曲线)、旧版 AgentENV 夹具、已退役的 Xarray 训练输入和旧资源准备包装。当前资源入口为 [prepare.py](../IDAX_sandbox/scripts/prepare.py)。原 `results/after/` 和 `results/paper-eval/` 中的唯一汇总表分别归入[标准 KVM](standard-kvm/results/comparison.csv)和[同栈验证](../IDAX_sandbox/results/paper_eval_summary.csv)，数据未改。

## 已结束的计划

已在上轮移出的 `file-lifecycle`、`version-reclamation`、`shale-comparison`、`unpatched-host`、`post-fork-sharing`、`history-reuse` 和 `standard-kvm` 的旧计划用 `08c506f9` 回查。换核前后的逐次表、分段计时和清单用 `9838113c` 回查。更早的评测工具可从 `9ff7608a` 读取。未提交的私有回执仅保留于各自批次。

~~~bash
git show 08c506f9:improvements/standard-kvm/OPTIMIZATION.md
git show 9838113c:improvements/standard-kvm/results/sprint/measurements.csv
git show 9838113c:improvements/unpatched-host/results/ept.csv
~~~
