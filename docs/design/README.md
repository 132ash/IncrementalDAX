# 系统设计

[HPDC ’27 论文主线](08-paper-narrative.md)是当前设计与论文的共同入口。它用两页文件在不同分支上的读写说明[核心洞见](08-paper-narrative.md#核心洞见)与[三个挑战](08-paper-narrative.md#三个挑战)。

| 设计问题 | 机制 | 对照实现 |
| --- | --- | --- |
| 不同根怎样找回同一文件页 | [按块版本重建共享](08-paper-narrative.md#机制一-按块版本重建文件页共享) | [文件偏移与来源解析](../../idaxfs/linux/idax/native_block.inc) |
| 修改如何隔离并进入下一代 | [页粒度写隔离与检查点交接](08-paper-narrative.md#机制二-页粒度写隔离与检查点交接) | [写入与页安装](../../idaxfs/linux/idax/native_cache.c) · [冻结与发布](../../IDAX_sandbox/src/agentenv/broker_capture.rs) |
| 历史层退出时怎样保留共享 | [选择性压实与安全回收](08-paper-narrative.md#机制三-保留共享的历史层回收) | [选择来源](../../IDAX_sandbox/src/storage/shared_compact.rs) · [回收租约](../../IDAX_sandbox/src/agentenv/native_gc.rs) |

当前 [IDAX 读路径与空闲页报告](08-paper-narrative.md#当前实现中的优化)对应 `standard-kvm-batched-report`。从[构建与开关](../../improvements/STATUS.md)核对版本，从 [C4 真实工具图](../evaluation/trajectories.md)和[评测证据](../evaluation/README.md)区分同版系统对照、独立工程批与历史实验。

## 独立研究与历史资料

- [延迟块绑定](09-late-block-binding.md)研究写回之前能否保住原始后备。该原型尚未完成机制验证，五图没有使用。
- [动机实验](01-motivation.md)记录早期 AgentENV 和静态 DAX 的成本。[原型实现](03-core-mechanisms.md)保留独立文件系统的映射窗口、交接和早期优化细节。
- [历史实验方法](06-evaluation-methodology.md)和[原始结果](07-evaluation-results.md)保留原章节编号和行号，供早期计划及物理页实验引用。
- 历史方案见[评测候选](../evaluation/archive/planning/candidates.md)、[试跑](../evaluation/archive/planning/pilot.md)、[完整评测](../evaluation/archive/planning/evaluation-guide.md)、[集成移植](../sandbox/idax_firecracker_agentenv_m1_plan.md)与[早期方向](../direction/next_step.md)。
