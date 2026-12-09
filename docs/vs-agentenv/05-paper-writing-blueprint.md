# 05. 论文写作映射蓝图与全量实验证据索引

> **本章定位**：把前面 4 章的技术对比直接“翻译”成一份**顶会系统论文（FAST / OSDI / SOSP）的逐节写作提纲**，附带**审稿人高频灵魂拷问应答库**与**全量实验证据一查即用总表**，让每一段论点都有精确源码和实测数字支撑。

---

## 1. 论文 §1–§6 逐节写作蓝图

| 论文章节 | 建议篇幅 | 核心叙事与必写内容 | 对应参考文档与配图素材 |
| :--- | :---: | :--- | :--- |
| **§1 Introduction** | 1.5 页 | ① 有状态 Agent 沙箱（GRPO/BPO/树搜索）的并发分叉特征；② 指出“块级 CoW + RAM 快照 CoW + 静态 DAX”三者均无法解决运行期增量文件缓存重复；③ 提出核心洞见：**Checkpoint 封层天然定义跨 VM 只读共享边界**；④ 用 3 个核心问题引出四大机制与核心量化结果（PFN −18%～−36%、文件缓存 −46%～−73%、snapshot 快 20%–48%、晚期分叉最高快 29.4%）。 | [00-story-and-key-ideas.md](../design/00-story-and-key-ideas.md) |
| **§2 Background & Motivation** | 1.5–2 页 | ① 原版 AgentENV（OverlayBD + Firecracker）的块/内存双管线简述；② **三个实证观察**：7 路文件缓存重复 56%–73%（Exp3）、清缓存 +82.3% 延迟雪崩（Exp2）、静态 DAX 离线重打包 ~3 s 且丢进程态；③ **正面反驳“直接靠 RAM 快照 CoW 共享文件缓存”**（见下方拷问 1）；④ 提炼三大系统核心难题。 | [01-architecture-diff.md](./01-architecture-diff.md) · [01-motivation.md](../design/01-motivation.md) |
| **§3 System Design（核心贡献）** | 4–4.5 页 | **§3.1 Architecture & Lifecycle Overview**：给出端到端架构图 + 一次 `Start → Read/Write → Fork → Multi-Gen` 全流程走查；<br/>**§3.2 In-Place Sealing & Incremental Block Indexing**：原位封层保 `inode` + `IDAXBLK1` 512 路 CoW Radix（启动 0 扫描、9 块/代）+ 同盘 hardlink 租约；<br/>**§3.3 Hybrid Page Cache & Dual-Window Access**：`ext4` 混合 XArray + 4 KiB 写时私有化（零 copy-up）+ 短期 `read` / 1 GiB 紧凑 `mmap` 双窗口（元数据 −98.75%）；<br/>**§3.4 Quiescent Handoff & Explicit ZERO RAM**：重排捕获顺序 + 活跃游标 64 页交接 + 三条件静止视图显式 ZERO 导出（拦截复用竞态、RAM 增量 −71.7%）；<br/>**§3.5 Sharing-Aware Selective Compaction & GC**：跳过高存活热层守 `inode` + 冻结态 `native_drain` + 有界 `NativeBlockGC`（磁盘 −83%、0 热页重复）。 | [02-lifecycle-flows.md](./02-lifecycle-flows.md) · [03-primary-mechanisms.md](./03-primary-mechanisms.md) |
| **§4 Implementation & Optimizations** | 1.5–2 页 | ① 两阶段验证路线（先 QEMU/KVM `idaxfs` 验证通用性，再零外部 API 变更移植至 Firecracker/AgentENV）；② Firecracker 底座适配（Platform-MMIO 64 GiB 独立只读 memslot、ACPI GSI、Linux 6.19 MSR、最小 seccomp）；③ **四项次要工程优化**（分阶段 EPT 预填、控制面批处理、进程内 Rust Broker + 合并启动、共享截止时间 VSOCK 重连）；④ **实证否决的 4 项负优化**（简短点出洞察）。 | [04-secondary-optimizations-and-tradeoffs.md](./04-secondary-optimizations-and-tradeoffs.md) · [05-implementation-overview.md](../design/05-implementation-overview.md) |
| **§5 Evaluation** | 3–3.5 页 | 围绕 5 个评估问题组织：EQ1 三仓库端到端（B1-vsock + 独立 `idaxfs` 18 场景）→ EQ2 并发扩展性（E2: N=1/4/7）→ EQ3 多代活链收敛与共享对比（E3 + F2/F3/F4 + K3）→ EQ4 关键机制消融（E4 + K1/K2 + M1→B1-vsock 演进）→ EQ5 正确性/隔离/故障注入铁证（P0–P4 / C1–C3 / 10 崩溃边界）。 | [06-evaluation-methodology.md](../design/06-evaluation-methodology.md) · [07-evaluation-results.md](../design/07-evaluation-results.md) |
| **§6 Discussion, Limitations & Related Work** | 1–1.5 页 | 六大权衡小结 + 四条诚实边界（RAM 祖先链协同合并、小仓库 early fork ~80 ms、单机同盘约束、饱和密度压测）+ 对比 OverlayBD / TrEnv-X / virtiofs-dax / Firecracker Snapshot / KSM。 | [04-secondary-optimizations-and-tradeoffs.md](./04-secondary-optimizations-and-tradeoffs.md) |

---

## 2. 审稿人高频灵魂拷问应答库（直接可用于 Motivation / Discussion）

1. **Q1：“Firecracker 恢复子沙箱本来就对父 VM 的内存快照做 `MAP_PRIVATE` CoW，为什么不直接把文件缓存留在 RAM 快照里靠 CoW 共享？”**
   - **答**：① **分叉后新读的文件完全无法共享**（RAM CoW 只覆盖分叉前父 VM 碰巧读在同 GPA 的页，子 VM 探索时新读的代码/测试各落各的 GPA，照样存 $N$ 份，实测仍有 56%–73% 冗余）；② **绑定 GPA 而非文件内容**，回收重读或跨分支立刻失效；③ **双份存储且严重膨胀 RAM 快照**（E4 消融证实不剥离旧文件缓存会使增量 RAM 快照膨胀 **3.5×**、保存慢 **3.2×**）。IDAX 按只读文件块身份跨 VM 共享，且把文件缓存彻底剥离出 RAM 快照。
2. **Q2：“为什么不直接用 KSM（Kernel Samepage Merging）在宿主机后台扫内存去重？”**
   - **答**：KSM 属于事后全内存周期性扫描，在短生命周期高频分叉的 Agent 沙箱中既来不及收敛，又持续消耗大量宿主机 CPU 并引入不可预测的写时复制抖动；IDAX 是**构造时即共享（sharing by construction）**，零后台扫描 CPU 开销。
3. **Q3：“为什么不在 Guest 里用 OverlayFS + virtiofs-dax，而是改 `ext4` 做混合页缓存？”**
   - **答**：OverlayFS 修改大文件哪怕 1 个字节都会触发整文件 copy-up；静态 virtiofs-dax 无法把运行期新写入的私有文件在 Checkpoint 时零拷贝原位晋升为只读共享层（重打包需 ~3 s 且断进程态）。IDAX 在 `ext4` 内做页级混合缓存，单页写隔离、零 copy-up、保留 100% POSIX 与进程连续性。
4. **Q4：“如果你们既省了磁盘又省了文件缓存，为什么 12 代连续覆写测试里整机总内存还在涨？”**
   - **答**：诚实拆分两层账本——F2/B3 实测已证明 IDAX 负责的 **native 磁盘占用（−83.0%）和正文共享 PFN（−77.9%）已彻底水平收敛**（稳定在 `65.7 / 45.5 MiB`）；整机总 PFN 的增长来自 AgentENV 原有未改动的**增量 RAM 快照祖先链**（`retired_ram_backing_pfn` 12 代增至 `1,112 MiB`），我们已在 Limitations 中明确指出下一步将把选择性后缀合并思想协同推广到 RAM 快照链。
5. **Q5：“你们在 Sphinx / Prettier 的 `early fork` 上为什么还是比 OverlayBD 慢了 ~80 ms？”**
   - **答**：拆解时间线可见 `rust_broker` 内部启动已压到 `29–36 ms`（快于原版很多），剩余 `+83–86 ms` 来自两项真实代价：① 为确保文件系统崩溃一致性和安全页交接，首次分叉执行了 `FIFREEZE` 强一致落盘（原版直接停 vCPU 不冻结 FS）；② AgentENV 上游 `start_resume()` 在冷态首次恢复存在附加盘与调度排队（连 OverlayBD 自身亦耗 `74–121 ms`）。而在大 RAM 仓库 Xarray 或晚期分叉上，IDAX 剥离旧缓存带来的 RAM 保存提速完全覆盖了冻结成本，直接追平并反超基线（最高快 **29.4%**）。

---

## 3. 全量实验证据一查即用总表

下表把论文中每一项**主要机制**与**次要优化**直接绑定到具体的实验编号、精确对比数据与原始报告文件：

| 类别 | 机制 / 优化项 | 对应实验 | 精确量化结果 | 原始报告路径 |
| :---: | :--- | :---: | :--- | :--- |
| **动机** | 跨 VM 文件缓存重复 | Exp3 (7 路) | GRPO 冗余 **56%–73%**（Xarray 浪费 `1.84 GiB`）；BPO 冗余 **29%–61%** | [01-motivation.md](../design/01-motivation.md) |
| **动机** | 清缓存延迟雪崩 | Exp2 (32 步) | 墙钟 `12.1 → 22.1 s`（**+82.3%**），主缺页增 **52×**；DAX 仅 `7.9 s`（`4 MiB` 缓存） | [01-motivation.md](../design/01-motivation.md) |
| **主要 1** | 原位封层 + CoW Radix 索引 | K3 (32 代) + P2/E3 | 正文额外拷贝 **0**；每代仅写 **9 个** `4 KiB` 索引块；8 代 vs 32 代封层 `25.43 vs 27.76 ms`；逐页共享铁证 100% 一致 | [07-evaluation-results.md](../design/07-evaluation-results.md) |
| **主要 2** | 短期 `read` + 1 GiB 紧凑 `mmap` 窗口 | K2 (7 VM 分散读) | 每 VM 元数据 `40 → 0.5 MiB`（7 VM `280 → 3.5 MiB`，**−98.75%**）；总 PFN **−13.97%**；区间 CPU **−37.45%** | [07-evaluation-results.md](../design/07-evaluation-results.md) |
| **主要 3** | 活跃游标枚举交接 | K1 (10k 历史+100 新) | 查询 `36.75 → 1.90 ms`（**19.3×**）；总 checkpoint `139.15 → 53.43 ms`（**−61.6%**） | [07-evaluation-results.md](../design/07-evaluation-results.md) |
| **主要 3** | 静止态三条件显式 `ZERO` RAM | E4 消融 + P3 压测 | RAM 增量 **−71.7%**、save **−68.6%**、fork 就绪 **−45.6%**、恢复 PFN **−56.9%**；P3 精准拦下 **5,440–6,048** 复用页零丢失 | [07-evaluation-results.md](../design/07-evaluation-results.md) |
| **主要 4** | DAX 感知选择性合并 + `native_drain` + `NativeBlockGC` | F2 / F3 / F4 + C1–C3 | 12 代 native 磁盘 **−83.0%**（`386.3→65.7 MiB`）、正文 PFN **−77.9%**（`205.5→45.5 MiB`）；比全后缀热页重复 **0 vs 64 MiB**、拷贝 **0.09 vs 128.46 MiB（1,427× 少）**、耗时 **13.1 vs 249.6 ms（19.1× 快）**；300 代峰值仅 **23** 来源；GC 单步 `0.61 ms` | [fork_compact report](../../IDAX_sandbox/improvements/fork_compact/experiment/report.md) |
| **次要 1** | 分阶段 EPT 预填（R2/R3 + M1.5 `128 KiB`） | Round 3 + M1.5 | 交接 `98.1 → 26.4 ms`（**−73.1%**）；Firecracker `child_load_window` `258 → 8.7–11.2 ms`；消灭 `1.38 s` 长尾 | [03-core-mechanisms.md](../design/03-core-mechanisms.md#L173-L195) |
| **次要 2** | VSOCK 缓冲批写 + 来源批准备 | `fork_compact` Phase 1 & 密度对照 | 1,024 行写 `26,632 → 1` 次 syscall（Xarray handoff `255.3 → 28.5 ms`）；4k 小文件 RPC `4,104 → 9` 次、fork 提速 **18.48%** | [fork_compact report](../../IDAX_sandbox/improvements/fork_compact/experiment/report.md) |
| **次要 3&4** | 进程内 Rust Broker + 合并启动 + 共享截止时间 VSOCK 重连 | `rust_broker` B1 / B2 / B1-vsock | `broker` 内部启动 `136–160 → 29–36 ms`；消灭 `181 ms` 重连悬崖；四组 `early fork` 均快于 Python（**−4.3%～−16.4%**） | [rust_broker report](../../IDAX_sandbox/improvements/rust_broker/experiment/report.md) |
| **端到端** | Firecracker 三仓库最新全栈实测（4 并发 7 分支） | B1-vsock (24 次回放) | **总 PFN −17.9%～−35.7%**，**文件缓存 −46.1%～−67.8%**，**start −8.1%～−19.1%**，**snapshot −20.1%～−47.7%**，Xarray `early` **−0.04% / −1.37%**、Xarray/Sphinx `late` **−29.4% / −1.1%**，独立 `late` **−18.8%**，工具 CPU **−0.6%～+1.5%** | [rust_broker report](../../IDAX_sandbox/improvements/rust_broker/experiment/report.md) |
| **扩展性** | 并发度扩展 + 独立跨平台原型验证 | E2 (`N=1/4/7`) + `idaxfs` 18 场景 | 7 并发文件缓存节省最高 **−72.7%**、边际内存降 **28.7%–32.9%**；独立 QEMU 原型总 PFN 降 **11%–43%**、restore 快 **14%–36%** | [07-evaluation-results.md](../design/07-evaluation-results.md) |

---

> **回到本目录总览**：[IncrementalDAX vs 原版 AgentENV 导读](./README.md) · **返回总目录**：[docs/README.md](../README.md)
