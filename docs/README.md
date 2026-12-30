# IncrementalDAX 技术文档

**当前 IDAX 评测默认构建为 `standard-kvm-batched-report`（`946901b4`）。** [代码版本 `2d0cbfb8` 的构建与回退](implementation/03-build-and-environment.md#当前-idax-评测构建)保留 Linux 自动预读，读封存文件时尽量复用同版来源，分支运行中批量向宿主报告客体已经释放的小块内存。

[C4 四路 BPO](evaluation/README.md#c4-四路-bpo) 的新版单次峰值为 **8.056 GiB**，整图耗时 **174.36 秒**。与同图历史组相比，峰值比保留缓存的 TrEnv-X 同栈代理 S 低 19.43%，比保存时清缓存的 D 低 11.23%。新版尚未完成同内核三组复测，保存开销见[当前数据表](../evaluation/test1-e2e/ACCEPTANCE.md#当前默认-idax-的-c4-bpo-结果)。

[当前实验方法](../evaluation/test1-e2e/README.md)说明为什么从固定工具和分叉改为自主解题、离线同图回放，怎样用 BPO 选择长序列工作负载，以及如何区分 RAM 导出、并发内存和文件页共享。

[HPDC ’27 论文主线](design/08-paper-narrative.md)从检查点封层出发，解释多个子沙箱怎样复用同一份历史文件页，以及各自写入后如何继续分叉。

| 阅读目的 | 从这里开始 |
| --- | --- |
| 查实采轨迹、冻结图、工具数和长序列 | [实采输入与导出](../evaluation/workloads/trajectories/README.md) · [C4 与 Maven 原件位置](evaluation/trajectories.md#去哪里找原件) · [17 次工具的分布](evaluation/trajectories.md#bpo-的-17-次工具如何分布) · [长序列覆盖](evaluation/trajectories.md#长序列已有覆盖与缺口) |
| 核对当前读取与空闲页报告 | [默认构建的源码路径](implementation/01-codebase-guide.md#默认构建的源码路径) · [运行时参数与计数](implementation/02-interfaces-and-protocols.md#14-空闲小块报告) · [复核方法](implementation/04-testing-and-verification.md#当前评测的核验入口) |
| 理解共享、写隔离和历史层回收 | [三个挑战](design/08-paper-narrative.md#三个挑战) · [与原生 AgentENV 的差异](implementation/01-codebase-guide.md#与原生-agentenv-的差异) |
| 查源码、接口或搭建环境 | [实现与验证](implementation/README.md) · [当前开关与回退](../improvements/STATUS.md) |
| 查实验进展 | [当前三图对照](../evaluation/test1-e2e/README.md) · [五系统方案](../evaluation/docs/README.md) · [历史时延复核](../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md) |
| 区分机制证据、整图成本和扩展性 | [评测证据](evaluation/README.md) · [五图单轮结果](../improvements/agent-rollout/results/ACCEPTANCE.md) |
| 运行任务或复算回执 | [工作负载](../evaluation/workloads/README.md) · [统一命令](../evaluation/README.md) · [阶段验收](../improvements/README.md) |
| 回查早期原型与独立设想 | [设计资料](design/README.md) · [旧路径和计划](../improvements/REFERENCES.md) |
