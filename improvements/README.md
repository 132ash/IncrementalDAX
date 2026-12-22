# IDAX 优化与验收

**当前阶段为[真实 Agent rollout 对照](agent-rollout/PLAN.md)，仅有测试方案。** 计划用 Xarray、Django、Ruff 的五张冻结图，比较 IDAX 和 AgentENV 的整图时延、内存峰值与积分。尚无当前组合的真实图成绩。

| 从哪里开始 | 可以确认什么 |
| --- | --- |
| [当前组合与小图数据](standard-kvm/results/CURRENT.md) | 标准宿主上两批五图总耗时接近 AgentENV。保留左路顺读、随机覆盖和双路恢复等差异 |
| [生效开关与回退](STATUS.md) | 常规 C、标准 KVM 上显式选择的 wake 组合、上游 A 和未采用的实验 |
| [评测入口](../evaluation/README.md) · [任务清单](../evaluation/workloads/README.md) · [构建](../evaluation/setup/README.md#冷启动和冻结) | 如何固定图、安装和预算，分开做诊断与计时 |
| [父 VM 等待](standard-kvm/results/PARENT.md) · [恢复与冻结](standard-kvm/results/LIFECYCLE.md) | 当前保留的机制及其各自对照，含回退和未测项 |

## 需要回查时

| 主题 | 计划与证据 |
| --- | --- |
| 标准 KVM | [基线](standard-kvm/PLAN.md) → [换核](standard-kvm/BOOT.md) → [优化](standard-kvm/OPTIMIZATION.md) · [三轮对照](standard-kvm/results/RESULTS.md) · [验收和筛选历史](standard-kvm/results/ACCEPTANCE.md)。原目标为定制内核 K，与当前上游 A 对照分开 |
| 宿主扩展与 Shale | [禁用私有接口](unpatched-host/PLAN.md) · [兼容性](unpatched-host/results/ACCEPTANCE.md) · [Shale 对照](shale-comparison/PLAN.md) · [机制验收](shale-comparison/results/ACCEPTANCE.md) |
| 保存与交接 | [写回计划](handoff/README.md) · [验收](handoff/results/ACCEPTANCE.md) · [原页所有权](page-cache-ownership/README.md) · [延迟块绑定](late-block-binding/PLAN.md) · [普通写回验证](late-block-binding/results/BASELINE.md) |
| 文件布局与释放 | [生命周期](file-lifecycle/PLAN.md) · [布局结论](file-lifecycle/results/ACCEPTANCE.md) · [回收计划](version-reclamation/PLAN.md) · [压实验收](version-reclamation/results/ACCEPTANCE.md) |
| 分叉后复用 | [分叉计划](post-fork-sharing/PLAN.md) · [诊断](post-fork-sharing/results/ACCEPTANCE.md) · [封层匹配](history-reuse/PLAN.md) · [写回前检索](history-reuse/EXPLORATION.md) · [离线验收](history-reuse/results/ACCEPTANCE.md) |
| 历史选型 | [工作集](performance/README.md) · [关键对照](evidence/README.md) · [整理记录](evidence/results/ACCEPTANCE.md) · [原计划引用位置](REFERENCES.md) |

[协作约束](../AGENTS.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)
