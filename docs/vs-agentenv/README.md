# IncrementalDAX vs 原版 AgentENV：论文写作导向的全栈对比与设计详述

> 当前应用实验见[任务采样与回放](../../evaluation/README.md)和[当前应用片段验收](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。本篇所述同栈 Firecracker 与独立文件系统实验沿用各自的历史条件。

> **本目录的定位**：专门服务于**系统论文写作与全栈架构对齐**。它不再把设计与工程混在一起泛泛而谈，而是以 **原版 AgentENV（Firecracker + OverlayBD）** 为明确参照系，**自顶向下、由浅入深**地逐层说明：
> 1. **原版 AgentENV 原来是怎么工作的**（精确到组件、数据流与内存/磁盘状态）；
> 2. **IncrementalDAX（`IDAX_sandbox` + `idaxfs`）在每一层改了什么、新设计了什么**（附架构图、全生命周期流程图与源码定位）；
> 3. **严格区分“主要核心机制（论文 Design 主体）”与“次要工程优化（论文 Implementation / Tuning）”**，以及实证否决过的方案；
> 4. **每一项改动到底起到了什么量化效果**，并直接映射到论文各章节与实验证据。

---

## 一眼看懂：原版 AgentENV vs IncrementalDAX 总览

**对外零改动**：原版 AgentENV 的 HTTP API、Go 分布式网关/调度器、`Orchestrator` 状态机、`SandboxBackend` trait、网络命名空间、`envd`、MMDS 与 CLI 命令 **100% 保持不变**。IncrementalDAX 仅在内部配置 `firecracker.storage_mode = "idax"` 下，对**存储、内存快照导出、Firecracker VMM、Host KVM 与 Guest 内核**做垂直协同改造：

| 系统层次 | 原版 AgentENV（`storage_mode = "overlaybd"`） | IncrementalDAX（`storage_mode = "idax"`） | 改动性质 | 核心效果 |
| :--- | :--- | :--- | :---: | :--- |
| **1. API / 编排 / 网络** | Axum API + `Orchestrator` + `FirecrackerSandbox` + `envd` | 外部接口完全不变；仅重构内部捕获顺序（`pause_to_dir`）并增加进程内 Rust Broker、同盘硬链接发布、`NATIVE_LEASES` 与 `NativeBlockGC` | **主要 + 次要** | 支持热态封层交接、零外部 API 变更、消除 4 个 Python 进程与冷启 |
| **2. 磁盘块存储层** | `uvm-ublk-daemon` + OverlayBD LSMT（`close_seal + restack` 封层，仅用于块设备 I/O） | `idax-native`（`ublk` + `O_DIRECT`）在原位封层基础上新增 **`IDAXBLK1` 4 KiB 不可变 Radix 块索引**、一次性 OCI 物化、**DAX 感知选择性后缀 Compaction** 与合并启动 | **主要机制** | 封层正文零拷贝、保留宿主机 `inode` 与热页缓存、12 代磁盘降 **83.0%**、热页重复 **0** |
| **3. 内存快照链路** | `Firecracker` 暂停后 `process_vm_readv` 导出脏页 → 叠加 OverlayBD memory LSMT → `memory ublk` + File Backend 恢复 | **复用原有 OverlayBD memory LSMT 与恢复链路**，但在暂停静止视图上新增**三条件显式 `ZERO` 导出**（区分 `ZERO` 与 `HOLE`） | **主要机制** | 彻底把已交接的旧文件缓存从增量 RAM 快照剥离（RAM 增量 **−71.7%**、保存 **−68.6%**） |
| **4. Firecracker VMM** | `1.15.1`（virtio-MMIO + 普通 `GuestMemory` + 无 DAX 设备） | 新增 **Platform-MMIO IDAX 设备** + 独立 **`64 GiB` 只读 KVM memslot** + `SCM_RIGHTS` Unix 控制通道 + `dirty_ranges.inc` + 补齐 Linux 6.19 `xstate` MSR | **主要 + 适配** | 暴露只读共享内存通道（独立于普通 `GuestMemory`，永不进 RAM 快照） |
| **5. Host KVM 内核** | 标准 Linux 6.19.9 KVM | 新增 `KVM_IDAX_SOURCE` ioctl、有界红黑树热区提示缓存（上限 4,096）与 `RET_PF_FIXED` 自适应邻页预映射 | **次要优化** | 加速共享页冷缺页与子沙箱恢复期有界预热 |
| **6. Guest 内核与助手** | 标准 Linux 6.19.9 `ext4` + `virtio-blk`（每 VM 独立文件页缓存） | `ext4_idax_map` 钩子 + **页粒度混合 `address_space` + 写时私有化 + 短期 `read` / 1 GiB 紧凑 `mmap` 双窗口** + `native_drain.inc` + `checkpoint_flush` + 常驻 VSOCK `guest-helper` | **主要机制** | 7 VM 元数据降 **98.75%**、零整文件 Copy-up、应用工具 CPU 基本持平（−0.6%～+1.5%） |

---

## 主要机制 vs 次要优化的分界原则

为了方便论文结构划分，本目录严格遵守一条**判定标准**：
- **主要核心机制（Primary Mechanisms → 论文 §3 Design）**：如果拿掉它，系统要么**无法实现增量文件缓存共享**，要么**省不下内存 / 触发数据损坏 / 长期运行必然膨胀失效**。共 **4 大核心机制**（见 [03-primary-mechanisms.md](./03-primary-mechanisms.md)）。
- **次要工程优化（Secondary Optimizations → 论文 §4 Implementation & Tuning）**：拿掉它们，增量共享机制、正确性与内存收益依然完全成立，但**关键路径时延（尤其是并发 Fork 延迟）会明显劣化**。共 **4 项重点工程优化 + 4 项实证否决方案**（见 [04-secondary-optimizations-and-tradeoffs.md](./04-secondary-optimizations-and-tradeoffs.md)）。

---

## 目录导航与推荐阅读顺序（自顶向下）

| 序号 | 文档 | 解决什么疑问 / 对应论文哪部分 |
| :---: | :--- | :--- |
| **01** | [01-architecture-diff.md](./01-architecture-diff.md) | **全栈架构对比**：原版 AgentENV vs IncrementalDAX 左右架构与内存对比图（`fig1`）、六层组件逐层 Diff（对应论文 §2 Background & §3.1 Overview） |
| **02** | [02-lifecycle-flows.md](./02-lifecycle-flows.md) | **全生命周期流程对比**：`Start`、`Read/mmap` & `Write`（`fig2`）、`Snapshot/Fork` 时间线泳道对比（`fig3`）、多代整合回收（`fig7`）（对应论文 §3 Overview & Walkthrough） |
| **03** | [03-primary-mechanisms.md](./03-primary-mechanisms.md) | **四大主要核心机制详述**：配套 4 张论文级原理图（`fig4` 原位封层与 Radix 树、`fig5` 2 MiB 稀疏元数据 vs 双窗口、`fig6` 静止态校验与 ZERO vs HOLE、`fig7` 选择性合并保 `inode` 共享）（对应论文 §3.2–§3.5 System Design） |
| **04** | [04-secondary-optimizations-and-tradeoffs.md](./04-secondary-optimizations-and-tradeoffs.md) | **次要工程优化、被否决方案与权衡**：配套三子 Fork 时延演进柱状图（`fig8`）、四项次要工程优化、4 项实证否决方案、完整 Tradeoffs 与当前边界（对应论文 §4 Implementation & §6 Discussion） |
| **05** | [05-paper-writing-blueprint.md](./05-paper-writing-blueprint.md) | **论文写作蓝图与证据总表**：按论文 §1–§6 组织的逐节提纲、审稿人常见拷问应答（含“为何不能直接靠 RAM 快照 CoW”）、以及“机制/优化 → 实验编号 → 精确数据 → 源码/报告链接”一查即用总表 |
