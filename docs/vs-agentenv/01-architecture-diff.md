# 01. 自顶向下全栈架构对比：原版 AgentENV vs IncrementalDAX

> 本章从宏观架构入手，先完整还原**原版 AgentENV** 的块存储与内存快照双管线，再对照给出 **IncrementalDAX** 的架构改造全景，最后逐层（Layer 1 → Layer 6）精确列出“原版怎么做 → 我们改了哪里 → 数据结构与代码落点 → 起了什么效果”。

---

## 1. 为什么原版 AgentENV 无法跨 VM 共享文件缓存？

先看**原版 AgentENV（OverlayBD + Firecracker）**与 **IncrementalDAX（`storage_mode = "idax"`）** 的全栈架构与内存布局直接对照：

![原版 AgentENV vs IncrementalDAX 全栈架构与内存对比](./figures/fig1_arch_compare.png)

**原版 AgentENV 架构的两条正交管线及其结构性局限**：
1. **块设备管线（磁盘层共享，内存层不共享）**：
   - `OverlayBD` 把镜像组织成多层不可变 LSMT 只读层 + 1 个可写 `upper`，经 `uvm-ublk-daemon` 暴露为 `/dev/ublkbN`，再以 `virtio-blk` 挂载给 Firecracker，Guest 在上面跑标准 `ext4`。
   - 原版 AgentENV 默认以缓冲方式打开 OverlayBD 正文文件。启用[下层直接读](../../evaluation/workloads/runner/README.md#调整-a-的读取与回收策略)后，根盘只读下层使用 `O_DIRECT`，可写层仍走缓冲。两种配置下，多个 VM 独立读取相同的块都可能分别填充各自的 guest 文件页缓存。
2. **内存快照管线（只能按父 VM 历史 GPA 碰运气 CoW，且会被文件缓存撑爆）**：
   - 暂停/分叉时，原版先暂停 vCPU，用 `process_vm_readv` 导出脏页写进新的 OverlayBD memory LSMT 层；子 VM 恢复时把叠加后的 memory LSMT 挂成只读 `memory ublk`，让 Firecracker `mmap(MAP_PRIVATE)` 按需 CoW。
   - 局限在于：① **分叉后各子 VM 新读的文件**落在各自不同的 GPA，父 RAM 快照对它们零共享；② 父 VM 此前缓存的文件页被原封不动写进 RAM 快照文件，既在磁盘上存双份，又让增量 RAM 快照膨胀 **3.5×**、保存慢 **3.2×**。

---

## 2. IncrementalDAX 的核心架构思路（如何改、为什么这样分层）

如上图右侧所示，IncrementalDAX 在**外部控制面（HTTP API / CLI / Orchestrator / 网络 / `envd` / MMDS）100% 不变**的前提下，只沿着 `storage_mode = "idax"` 垂直打通一条跨 VM 只读文件共享通路：

- **读未改文件走共享通路**：基础层与历次 Checkpoint 原位封存出来的只读层保留同一个宿主机 `inode`，通过 Firecracker 独立的 `64 GiB` 只读 KVM memslot 映射给所有并发 VM，宿主机物理内存里**全机只存 1 份页缓存**；
- **写任何文件走标准私有路径**：Guest 内核在 `ext4` 中维护页粒度混合缓存，首次改写某一页时仅对该 `4 KiB` 页就地私有化并经 `virtio-blk` + `idax-native (O_DIRECT)` 落盘到本代私有 `upper`；
- **增量 RAM 快照彻底瘦身**：Checkpoint 时把本代新写并缓存在 Guest 里的私有文件页交给共享层，停机静止校验后以**显式 `ZERO`** 写入原有 OverlayBD memory LSMT 格式，让 RAM 快照只存真正的进程匿名内存与内核状态。

---

## 3. 六层组件逐层 Diff：原版 vs IncrementalDAX

下面自顶向下逐层对照每一处改动，明确标出其属于 **【主要机制】** 还是 **【次要优化 / 平台适配】**。

### Layer 1：AgentENV 控制面与生命周期编排（`src/sandbox/firecracker/` & `src/image/cache/`）

| 维度 | 原版 AgentENV | IncrementalDAX 改造 | 代码落点 | 性质 | 起到什么效果 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **捕获顺序 (`pause_to_dir`)** | 先暂停 vCPU，再做磁盘封层和 RAM 导出 | **重构公共捕获入口**：在 vCPU **运行中**完成冻结 → 存储封层 → 切根 → 页交接 → 空闲页上报，**然后才暂停 vCPU** 并导出静止态 RAM | `build/integrated/patches/agentenv.patch` (`sandbox.rs`) + `broker_capture.rs` | **主要机制** | 让 Guest 能在冻结态完成页交接与内存归还，避免先停 vCPU 导致 Guest 卡死 |
| **产物发布与租约** | `artifacts.rs` 发布快照时允许跨盘静默 copy fallback；无只读来源 FD 租约 | 强制同文件系统 `hardlink`（跨盘返回 `EXDEV`，禁止静默复制）；在 `RuntimeArtifactSet` 挂接 `NATIVE_LEASES` 持有只读来源与节点 FD | `src/agentenv/idax.rs` + `image/cache/service.rs` | **主要机制** | 严格保证跨 VM 映射同一宿主机 `(st_dev, st_ino)` 真共享；删父沙箱不破坏子沙箱与快照 |
| **后台空间回收** | 仅随快照删除清理磁盘层，未解耦活链中的退役只读文件 | 新增独立于 RAM 祖先链的后台有界 **`NativeBlockGC`**（每轮扫描 ≤ 64 候选，二次校验 inode + `flock` 安全 `unlink`） | `src/agentenv/native_gc.rs` | **主要机制** | 12–300 代连续演化下零积压回收退役层，单步仅 `0.61 ms` |
| **每沙箱控制进程** | 直接通过 `UblkDaemonClient` 与全局守护进程通信 | 初期用每沙箱 `broker.py` 子进程；后期下沉为 AgentENV **进程内 Rust Broker**（`spawn_blocking` + RAII `OwnedFd`） | `src/agentenv/{broker,broker_io}.rs` | **次要优化** | 移除 4 个并发 Python 进程与 ~100–130 ms 冷启，内部启动压至 `29–36 ms` |

### Layer 2：块存储层（`storage/overlaybd/` vs `idax-native`）

| 维度 | 原版 AgentENV (`OverlayBD`) | IncrementalDAX (`idax-native`) | 代码落点 | 性质 | 起到什么效果 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **基础镜像准备** | 直接用 OCI LSMT 压缩层按需块读 | 首次启动将 OCI LSMT 基础层**一次性物化**为 `4 KiB` 对齐的只读正文与 Radix 根，按 `(dev, ino, size, mtime)` 缓存在 `native-cache` | `src/storage/materialize.rs` | **主要机制** | 同机所有沙箱共享同一组基础只读 `inode` 与宿主机物理页 |
| **Checkpoint 封层与索引** | `close_seal + restack` 将 live `upper` 变为最新只读层，无块级 DAX 共享索引 | 保留原位零拷贝封层（尾部追加 native index/trailer，**保留原 `inode` 与偏移**），并增量 CoW 更新 **`IDAXBLK1` 4 KiB 不可变 Radix 块索引**（512 路扇出） | `idaxfs/dependencies/agentenv.patch` (`shared_index.rs`, `native_index.rs`) + `native.rs` | **主要机制** | 正文拷贝为 0；每代仅写 ~9 个索引块；启动发布 **0 条**文件记录；宿主机热缓存无缝延续 |
| **多代整合（Compaction）** | 仅支持面向块存储的全后缀合并（会重写全部后缀层，改变文件 `inode`） | 新增 **DAX 感知选择性后缀 Compaction**（`protected_prefix` 保护基础层，低存活率 `<30%` + 槽位预算 `24≪256` 双触发，**跳过高存活热层**） | `src/storage/shared_compact.rs` | **主要机制** | 12 代磁盘降 **83.0%**、正文 PFN 降 **77.9%**；比全后缀合并热页重复 **0 vs 64 MiB**、拷贝少 **1,427×**；300 代突破 256 槽位 |
| **存储进程启动** | 经 `uvm-ublk-daemon` 复用常驻进程 | 新增 `native-serve-hybrid --ready-fd 0` 单进程合并初始化与服务，经 `CLOEXEC` 管道通知就绪 | `src/storage/combined.rs` | **次要优化** | 消除二次 `exec` 与 `ublk.json` 轮询延迟 |

### Layer 3：内存快照链路（`overlaybd_snapshot.rs` & Firecracker `vstate/memory.rs`）

| 维度 | 原版 AgentENV | IncrementalDAX 改造 | 代码落点 | 性质 | 起到什么效果 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **脏页导出语义** | 仅导出脏页数据块；未变脏区域省略为 `HOLE`（恢复时继承父层旧页）。**从不主动清零旧文件缓存** | 暂停静止屏障后，通过**三条件校验**（`discarded` 候选 ∧ 非 KVM/SW dirty ∧ `/proc/self/pagemap` 非 present/swapped），输出 `DirtyMemoryRange { zeroed: true }`，直接复用 OverlayBD 既有的 `SegmentMapping.zeroed` | `src/firecracker/dirty_ranges.inc` + `build/integrated/patches/agentenv.patch` (`overlaybd_snapshot.rs`) | **主要机制** | 在零数据丢失前提下把已交接文件页从增量 RAM 快照彻底清除（RAM 增量 **−71.7%**、save **−68.6%**、恢复 PFN **−56.9%**） |
| **恢复链路** | 叠加 memory LSMT → 只读 `memory ublk` → File Backend `mmap(MAP_PRIVATE)` | **100% 复用原版恢复链路**（无需新内存格式，零页区直接返回零页） | 复用原版 | — | 降低维护与兼容性风险 |

### Layer 4 & Layer 5：Firecracker VMM 与 Host KVM

| 维度 | 原版 AgentENV | IncrementalDAX 改造 | 代码落点 | 性质 | 起到什么效果 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **设备与地址空间** | 仅 `GuestMemory`（普通 RAM memslot）+ virtio-MMIO 设备，`pci=off` | 保持 `pci=off`，新增 **Platform-MMIO IDAX 设备**（128 KiB 控制区 + 高地址 **`64 GiB` 独立只读 KVM memslot**，不计入 `GuestMemory`、永不进 RAM 快照） | `src/firecracker/idax.rs` + `build/integrated/patches/firecracker.patch` | **主要机制 / 平台适配** | 为只读共享文件页提供零拷贝物理直通通道，且与普通 RAM 彻底隔离 |
| **只读 FD 传入与安全隔离** | HTTP API 不支持传 FD；默认严格 seccomp | 新增每沙箱 `0600` Unix Socket 经 `SCM_RIGHTS` 传只读 FD（校验 `O_RDONLY` 与无写位）；保持 seccomp 开启仅增量放行 5 个最小 syscall；补齐 Linux 6.19 `IA32_XSS`/`IA32_XFD` MSR | `src/firecracker/idax.rs` + `msr.rs` + seccomp 补丁 | **平台适配** | 满足 Firecracker 安全模型与 Linux 6.19.9 完整状态恢复 |
| **恢复与交接期页表预填** | 无只读共享页表预填 | Host KVM 新增 `KVM_IDAX_SOURCE` + 4,096 区间提示缓存 + 邻页预映射；Firecracker 新增 `prepare-source-batch`、交接期临时 `eager=false` 与 `128 KiB` 恢复预填预算 | `idaxfs/linux/host-kvm/` + `src/firecracker/idax.rs` | **次要优化** | 交接耗时降 **73.1%**；消除 `16 MiB` 同步预填导致的秒级 fork 长尾 |

### Layer 6：Guest Linux 6.19.9 内核与常驻 Helper

| 维度 | 原版 AgentENV | IncrementalDAX 改造 | 代码落点 | 性质 | 起到什么效果 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **文件页缓存与写隔离** | 纯 `ext4` + 普通 `address_space`（全为私有 4 KiB folio） | 保留标准 `ext4`，挂接 `ext4_idax_map`，扩展 `address_space` XArray **混合存放只读共享范围与普通 4 KiB folio**；首次写按 4 KiB 原地私有化并走标准块路径 | `idaxfs/linux/idax/{native_cache.c,native_block.inc,native_ranges.inc}` + `linux-{filesystem,memory}.patch` | **主要机制** | 100% 兼容 POSIX；零整文件 Copy-up；改 1 页仍共享其余 99%+ 页 |
| **读/映射元数据控制** | 无设备页元数据问题（因为没用 DAX） | 按访问模式分流：**`<512 KiB` 短期 `read` 窗口**（长期元数据 = 0）+ **顶部 `1 GiB` 紧凑 `mmap` 窗口**（4 KiB 密集打包）+ `lazy_memmap` 按需 `dev_pagemap` | `native_short_read.inc` + `native_tail.inc` + `native_window.inc` + `page_map.c` | **主要机制** | 7 VM `struct page` 元数据从 `280 → 3.5 MiB`（**−98.75%**），总 PFN 再降 **13.97%** |
| **交接、驱逐与空闲页上报** | 仅标准 `virtio-balloon` 异步报告，无文件页交接或绑定驱逐 | 新增活跃文件集合标记 + `(ino, page, epoch)` 游标 64 页交接；`native_drain.inc` 冻结期安全驱逐退役绑定（保守跳过脏页/真实 GUP pin）；`page_reporting` 新增 `checkpoint_flush` 同步触发 16 轮报告 | `native_catalog.inc` + `src/guest/native_drain.inc` + `linux-memory.patch` | **主要机制** | 交接查询提速 **19.3×**；支持安全归还 RAM 与清零退役层引用 |
| **Guest 协调助手** | 仅 `envd` 处理业务命令 | 只读 `/dev/vda` tools 盘内置静态 musl **`guest-helper`**（`AF_VSOCK :10555`）：预开 FD 防冻结自锁、严禁超时自动解冻、有界缓冲单次 JSON 写（26,632→1 次 syscall） | `src/guest-helper/src/main.rs` | **主要（安全契约）+ 次要（缓冲批写）** | 杜绝冻结不一致灾难；消除 26k 次碎片 VSOCK 写（Xarray handoff 255 → 28.5 ms） |

---

## 4. 内存与物理页布局对比（核心本质一目了然）

```text
【原版 AgentENV：N 台并发 VM】
  宿主机物理内存 = VM_1(匿名RAM + 文件缓存副本1) + VM_2(匿名RAM + 文件缓存副本2) + ... + VM_N(匿名RAM + 文件缓存副本N)
                   └─────────────── N 份一模一样的代码/依赖页（56%–73% 冗余）───────────────┘
  增量 RAM 快照  = 父 VM 匿名脏页 + 父 VM 历史文件缓存（双份存盘，体积膨胀 3.5×）

【IncrementalDAX：N 台并发 VM】
  宿主机物理内存 = 宿主机只读来源页缓存（所有基础层+历次封存层，全机仅 1 份物理 PFN！）
                 + VM_1(匿名RAM + 极少量本代私有写页 + 0.5 MiB 紧凑元数据)
                 + ...
                 + VM_N(匿名RAM + 极少量本代私有写页 + 0.5 MiB 紧凑元数据)
  增量 RAM 快照  = 仅保留真实匿名脏页与内核态（已交接旧文件缓存以显式 ZERO 剥离，体积 −71.7%）
```

---

> **下一篇**：[02. 全生命周期端到端流程图对比（Start / Read / Write / Snapshot / Fork / GC）](./02-lifecycle-flows.md)
