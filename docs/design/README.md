# 第一部分：系统设计（System Design）

**论文讨论**可先读[文件先写成，盘块后分配，数据能否留在原处？](09-late-block-binding.md) 这一候选设计仍需实现。已有的 ext4、OverlayBD 和只读增量 DAX 机制与实测边界见[从块快照重建跨虚机的文件页共享](08-paper-narrative.md)。

> 实验数据见[整图对照](../../improvements/standard-kvm/results/EVIDENCE.md#历史选型)和[阶段验收](../../improvements/README.md)。第 0 至 7 章沿用各自的历史构建和实验条件。

本部分参考 **FAST / OSDI / SOSP** 等顶级系统会议论文的组织方式，系统性地阐述 **IncrementalDAX（IDAX）** 从问题提出、架构设计、关键机制、设计取舍、两阶段工程实现到实验评估的完整脉络。

即使此前对虚拟化内存管理、Linux 页缓存或 AgentENV 沙箱了解不多，按章节顺序阅读也能由浅入深地理解每一个设计决策背后的原因与量化证据。

---

## 已有系统的设计与评测脉络

```mermaid
flowchart LR
  M["01. 研究动机<br/>为何块 CoW 与静态 DAX<br/>均无法兼顾高密度与增量演化"] --> C["02. 挑战与架构<br/>五大挑战、六层组件<br/>与三级地址映射"]
  C --> K["03. 核心技术点<br/>Radix 索引 / 混合缓存与窗口 /<br/>原位封层与交接 / 迭代优化"]
  K --> T["04. 取舍与局限<br/>八大设计权衡<br/>与硬性系统边界"]
  T --> I["05. 两阶段实现<br/>独立 idaxfs (QEMU)<br/>→ AgentENV (Firecracker)"]
  I --> EM["06. 实验设计<br/>EQ1–EQ4、公平控制<br/>与精确 PFN 口径"]
  EM --> ER["07. 实验结果<br/>Firecracker E1–E4 +<br/>idaxfs 矩阵与透明边界"]
```

---

## 章节导航

| 章节 | 文件 | 核心回答的问题 |
| :--- | :--- | :--- |
| **早期设计导读** | [00-story-and-key-ideas.md](00-story-and-key-ideas.md) | 从实证观察到设计取舍，介绍早期系统实现与端到端实验结果。 |
| **第 1 章** | [01-motivation.md](01-motivation.md) | 有状态 Agent 沙箱的内存瓶颈究竟在哪里？为什么 `O_DIRECT`、drop cache、ballooning 和静态 DAX 都无法彻底解决？Exp1–Exp3 动机实验揭示了什么？ |
| **第 2 章** | [02-challenges-and-architecture.md](02-challenges-and-architecture.md) | 在独立 VM 强隔离下实现增量文件缓存共享面临哪五大核心挑战？IDAX 如何通过六层组件和三级地址映射化解它们？架构是如何从 A1 演进到最新 Firecracker 移植版的？ |
| **第 3 章** | [03-core-mechanisms.md](03-core-mechanisms.md) | 四大核心机制如何协同工作（按需 Radix 块索引、混合页缓存与双窗口、`ext4` 写时私有化、原生 Checkpoint/交接/恢复）？Round 1–3 与 M1.5 如何通过根因剖面逐层击破瓶颈（包括哪些被否决的方案）？ |
| **第 4 章** | [04-tradeoffs-and-limitations.md](04-tradeoffs-and-limitations.md) | 每一项关键技术选择换来了什么收益、付出了什么代价、在什么场景最有效？当前系统存在哪些硬性边界（256 槽位、本机 inode、单会话 GC、全栈侵入性）？ |
| **第 5 章** | [05-implementation-overview.md](05-implementation-overview.md) | 独立文件系统 `idaxfs/` 如何在 Linux 6.19.9 + QEMU + KVM 上落地？移植到 `IDAX_sandbox/`（AgentENV + Firecracker）时又攻克了哪些特有难题（Platform-MMIO、ACPI GSI、Linux 6.19 MSR、无竞态显式 ZERO RAM、同盘 hardlink Repository、VSOCK 重连）？ |
| **第 6 章** | [06-evaluation-methodology.md](06-evaluation-methodology.md) | 如何科学、公平地评估有状态 Agent 沙箱文件系统？EQ1–EQ4 如何设计？三个真实仓库和 GRPO/BPO/TVCache 策略如何回放？宿主 PFN 并集与 `cgroup` 指标如何定义？ |
| **第 7 章** | [07-evaluation-results.md](07-evaluation-results.md) | Firecracker 论文评估（E1–E4，40 组有效实验）与独立 `idaxfs`（Round 3 + 18 场景矩阵 + K1–K3 微基准）的完整数据、核心结论与诚实边界是什么？ |
| **第 8 章** | [08-paper-narrative.md](08-paper-narrative.md) | ext4、OverlayBD 和增量 DAX 怎样让本代的私有写入成为后继可重建的共享读来源？ |
| **第 9 章 · 候选主张** | [09-late-block-binding.md](09-late-block-binding.md) | 能否等 ext4 分配盘块后，让 OverlayBD 直接引用最初接收写入的后备？ |
| **版本回收专题** | [试验前推导](version-reclamation-analysis.md) · [验收](../../improvements/standard-kvm/results/EVIDENCE.md#版本回收) | 多个检查点如何在释放旧版本时减少重复搬迁？ |

---

> 如需直接查看代码目录地图、ioctl/QMP/Socket/VSOCK 接口定义、编译测试命令或接入新实验的步骤，请前往 **[第二部分：代码实现与实验开发指南](../implementation/README.md)**。
