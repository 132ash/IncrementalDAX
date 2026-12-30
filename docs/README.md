# IncrementalDAX 技术文档

[HPDC ’27 论文主线](design/08-paper-narrative.md)从检查点封层出发，解释多个子沙箱怎样复用同一份历史文件页，以及各自写入后如何继续分叉。

| 阅读目的 | 从这里开始 |
| --- | --- |
| 理解共享、写隔离和历史层回收 | [三个挑战](design/08-paper-narrative.md#三个挑战) · [与原生 AgentENV 的差异](implementation/01-codebase-guide.md#与原生-agentenv-的差异) |
| 查源码、接口或搭建环境 | [实现与验证](implementation/README.md) · [当前开关与回退](../improvements/STATUS.md) |
| 查五系统主实验 | [回放条件、指标与系统边界](../evaluation/docs/README.md) · [最近时延复核](../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md) |
| 区分机制证据、整图成本和扩展性 | [评测证据](evaluation/README.md) · [五图单轮结果](../improvements/agent-rollout/results/ACCEPTANCE.md) |
| 运行任务或复算回执 | [工作负载](../evaluation/workloads/README.md) · [统一命令](../evaluation/README.md) · [阶段验收](../improvements/README.md) |
| 回查早期原型与独立设想 | [设计资料](design/README.md) · [旧路径和计划](../improvements/REFERENCES.md) |
