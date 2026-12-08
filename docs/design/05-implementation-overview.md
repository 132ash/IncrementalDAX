# 第 5 章：两阶段实现介绍（Implementation: Standalone FS & AgentENV Port）

> **一句话理解本章**：IncrementalDAX 采用“**先在独立文件系统原型（`idaxfs/`）中打磨核心机制与极限性能，再零外部 API 变更地移植到真实 Agent 沙箱平台（`IDAX_sandbox/`，AgentENV + Firecracker）**”的两阶段工程路线。本章先介绍独立文件系统的五层实现，再重点拆解移植到 Firecracker + AgentENV 时遇到的七项特有系统难题及关键工程解法。

---

## 5.1 阶段一：独立文件系统实现（`idaxfs/`，QEMU + KVM）

`idaxfs/` 是一套自包含的增量直接映射文件系统原型，基于 **Linux `6.19.9`（Guest 与 Host KVM）、QEMU `8.2.2` 和 Rust `1.94.0`** 构建，用于在完全可控的虚拟化环境中快速验证核心文件系统、页缓存、封层与多分支恢复算法。

### 1. Guest 内核：`ext4` 钩子与内置 IDAX 驱动（`idaxfs/linux/idax/` + `patches/`）
- **最小侵入式 VFS / `ext4` 挂钩（`linux-filesystem.patch`、`linux-memory.patch`）**：
  - 在 `ext4_inode_operations` 中接入 `idax_map = ext4_idax_map`，向 IDAX 暴露 `(inode, file_offset) → logical_block` 映射；
  - 在 `mm/filemap.c`、`mm/memory.c`、`mm/truncate.c` 及 `fs/ext4/{file.c,inode.c,super.c}` 的读、写、缺页、`mkwrite`、截短、驱逐与卸载路径插入轻量回调（`idax_cache_*`、`idax_catalog_*`）；
  - 在 `mm/page_reporting.c` 增加 `checkpoint_flush` 参数接口，支持分支交接后同步推进最多 16 轮 `order=9` 空闲页报告。
- **内置驱动模块（`drivers/block/idax/`）**：
  - **混合缓存与双窗口**：`native_cache.c` 整合 `native_block.inc`（按需遍历 4 KiB radix 树）、`native_short_read.inc`（`<512 KiB` 短期窗口）、`native_tail.inc`（EOF 尾页处理）、`native_window.inc`（顶部 1 GiB 紧凑窗口 `genalloc`）和 `native_ranges.inc`（XArray 共享范围管理）；
  - **按需设备页描述**：`page_map.c` 按需为被访问的 2 MiB 区间注册 `dev_pagemap`，绝不为整个 aperture 预先分配 `struct page`；
  - **设备与控制面**：`idax.c` 驱动 PCI 设备（Vendor `0x1b36` / Device `0x0015`，BAR0 `128 KiB` 控制区 + BAR2 `4 GiB` 64-bit aperture），并注册 `/dev/idax-control` 字符设备暴露全部 ioctl。

### 2. QEMU `incremental-dax` PCI 设备（`idaxfs/linux/qemu/idax.c`）
- 维护最多 1,024 条绑定槽位（`IDAX_MAX_BINDINGS`），记录每条只读来源的 `binding`、`generation`、`layer`、偏移/长度、`(st_dev, st_ino)`、引用计数与租约 FD；
- 处理 Guest MMIO 请求：`IDAX_REG_WINDOW` 同步执行 `MAP`/`UNMAP`/`PREPARE`，`IDAX_REG_PREPARE` 通过两个 64 字节 DMA 槽位执行上限 16 MiB 的异步准备；
- 通过 QAPI（`idax.json`）暴露完整的控制面命令，包括 `x-idax-bind-ranges`、`x-idax-prefault-data`（支持封存 `memfd` 与 `source-only` 模式）、`x-idax-window-policy`（交接期临时切换 `eager=false/true`）、`x-idax-source-policy` 与 `x-idax-register-sources`。

### 3. Host KVM 只读来源扩展（`idaxfs/linux/host-kvm/`）
- 在宿主机 KVM 增加 VM 级 `KVM_IDAX_SOURCE` ioctl（`0xe1`）和有界提示缓存 `idax_hints.h`（红黑树 + FIFO，最多保留 `4,096` 个区间，支持快照导出与恢复导入）；
- 当只读 memslot 发生 `RET_PF_FIXED` 时，按自适应顺序策略（`16 → 64 → 512` 页）或有界窗口对邻页执行预映射，并在重缺页时调用 `vfs_fadvise(POSIX_FADV_WILLNEED)`；配合标准 `KVM_PRE_FAULT_MEMORY` 支持恢复期预热。

### 4. 每沙箱 Rust Native 存储服务（`idaxfs/src/bin/support/native.rs`）
- 基于 `libublk` + `io_uring` 向每个沙箱提供独立 `ublk` 块设备；复用经 `dependencies/agentenv.patch` 增强的 OverlayBD 存储库（新增 `shared_index.rs`、`native_index.rs`、`native_snapshot.rs`）；
- 正文 FD 开启 `O_DIRECT`，读写请求持共享 `RwLock` 读锁，`FLUSH`/`FUA`/`checkpoint`/`block-root` 持独占写锁；
- 收到 Unix 控制 socket 的 `checkpoint` 命令后，原位封存当前 `upper.data`、打开新 upper、CoW 更新 4 KiB radix 索引并原子发布 `image.json`。

### 5. Python 编排控制器（`idaxfs/linux/qemu/native_catalog.py` 等）
- 统筹沙箱启动、`block-root` 下发、`NativeCatalog.handoff()` 交接期策略切换（`try/finally` 保障恢复 `eager=true`）、并行来源预读、VM 内存快照与子分支恢复；
- `native_block_gc.py` 实现单会话有界 `BlockGC`（保护 active / retained / guest_roots，每轮扫描 `≤ 64` 候选，二次校验 inode + `flock` 删除）。

---

## 5.2 阶段二：移植到 AgentENV / Firecracker 沙箱（`IDAX_sandbox/`）

将研究原型落地到真实 Agent 沙箱平台 **AgentENV（基于 Firecracker 微虚拟机）**，远不止“把 C 设备翻译成 Rust”。Firecracker 的极简架构（默认无 PCI、强 seccomp 沙箱、增量 LSMT 内存快照、VSOCK 通信、本地 POSIX Repository）带来了**七个独立文件系统阶段未曾遇到的特有工程挑战**。

为不污染 `idaxfs/` 与 `baselines/AgentENV/`，移植工作在独立目录 `IDAX_sandbox/` 中完成：通过脚本在 `vendor/` 中生成隔离副本并应用 `src/` 模块与 `patches/` 补丁。核心设计目标非常克制：**外部 `SandboxBackend` trait、全部 `aenv` CLI 命令和 HTTP API 保持 100% 不变**，仅在内部配置中增加 `firecracker.storage_mode = "overlaybd" | "idax"` 开关；并直接继承 Round 3 定版优化（内置 `handoff_source_only` + `handoff_lazy_windows`，明确不带入未证成立或默认关闭的 `sidecar`、`direct-pfn` 与 `singleflight`）。

```mermaid
flowchart LR
  CLI["aenv CLI / HTTP API<br/>(外部接口 100% 不变)"] --> AENV["AgentENV FirecrackerSandbox<br/>(storage_mode = idax)"]
  AENV --> FC["Firecracker 1.15.1-patch-v1<br/>(Platform-MMIO + 单只读 memslot + 显式 ZERO RAM)"]
  AENV --> BRK["每沙箱 IDAX Broker (Python)<br/>(管理捕获事务、来源 hardlink 与 FD 租约)"]
  BRK --> NAT["idax-native (Rust + ublk O_DIRECT)<br/>(复用 idaxfs native.rs + OCI 物化)"]
  NAT --> EXT4["Guest ext4 (/dev/vdb)"]
  BRK -- "Unix SCM_RIGHTS (只读来源 FD)" --> FC
  BRK -- "AF_VSOCK :10555 (带事务 ID)" --> HLP["常驻 Guest Helper<br/>(位于只读 tools 盘 /dev/vda)"]
  HLP --> EXT4
  AENV --> RAM["既有增量 RAM LSMT + memory ublk + File Backend<br/>(复用 OverlayBD zeroed mapping)"]
```

### 移植核心技术一：设备路线选型 —— Platform-MMIO + 独立 64 GiB 只读 Aperture
在动手写代码前，P0 阶段先对 Firecracker `90288c397`（`pci_mngr.rs`）进行了四项 PCI 必需能力核查（详见 [device-route.md](../../IDAX_sandbox/docs/device-route.md)）：
1. 自定义非 virtio `PciDevice`：`PciDevices` 挂载路径仅支持 virtio；
2. `128 KiB` BAR0 + `64-bit` 大容量 BAR2：当前管理器仅注册 virtio capability BAR；
3. 现有 guest `idax.c` 的 MSI/INTx：Firecracker PCI 仅支持 MSI-X，IRQ 表全零；
4. 自定义设备快照恢复：`PciDevicesState` 仅枚举已知 virtio 设备。

四项均不满足“顺畅复用”，因此果断采用 **Platform-MMIO + 独立 64-bit 只读 GPA aperture**，两侧（IDAX 与 OverlayBD）统一保持 `pci=off` 与 virtio-MMIO：
- **地址布局**：`128 KiB` 控制 MMIO 位于 32 位 MMIO 区（通常 `0xc0020000`，使用 GSI 5）；`64 GiB` 数据 aperture 位于高地址（通常 `0x4000000000`，顶部 `1 GiB` 为紧凑 mmap 窗口），通过启动参数 `idax_mmio=<ctrl>,<aperture>,<cap>,<gsi> memmap=<cap_KiB>$<aperture> idax.lazy_memmap=1` 暴露给 guest。
- **Guest 发现层解耦（`src/guest-platform.inc` + `patches/guest-discovery.patch`）**：将原有 `idax` 驱动中对 `&d->pci->dev` 的依赖抽象为通用 `struct device *dev`（保留 PCI 驱动完整可用），并显式校验 `region_intersects(..., IORESOURCE_SYSTEM_RAM) == REGION_DISJOINT`，确保 aperture 永不误入 buddy allocator。
- **攻克 Linux `6.19.9` 在 Firecracker 下的两处底层坑点**：
  1. **ACPI GSI → Linux IRQ 翻译**：因 `idax-mmio` 走启动参数而非 DSDT ACPI 资源，不能把 GSI 5 直接当成 Linux IRQ 5，必须在 `idax_platform_probe()` 中调用 `acpi_register_gsi(dev, irq, ACPI_EDGE_SENSITIVE, ACPI_ACTIVE_HIGH)` 获取真实 IRQ；
  2. **补齐 xstate MSR 保存白名单**：原 Firecracker 未保存 `IA32_XSS`（`0x0da0`）与 `IA32_XFD`/`IA32_XFD_ERR`（`0x01c4`），导致 Linux `6.19.9` 恢复时触发 `XRSTORS #GP`，已在 `msr.rs` 中补齐。

### 移植核心技术二：单只读 KVM Memslot、`SCM_RIGHTS` 控制面与最小 Seccomp
在 `IDAX_sandbox/src/firecracker/idax.rs` 中用 Rust 重构了 Firecracker 侧 IDAX 设备：
- **单只读 memslot**：VMM 启动时预留一整段 `64 GiB` `PROT_READ | MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE` 连续 HVA，仅消耗 **1 个 `KVM_MEM_READONLY` KVM memslot**，且完全独立于 Firecracker 的普通 `GuestMemory`（永不进入 virtio DMA，也不进入 RAM 快照导出）；
- **`SCM_RIGHTS` 控制通道**：由于 Firecracker 原生 HTTP API 无法传递文件描述符，新增每沙箱内部 Unix Socket（`IDAX_CONTROL_SOCKET`，权限 `0600`），挂入 VMM `EventManager` 事件循环，专门接收 broker 通过 `SCM_RIGHTS` 传入的只读来源 FD，校验 `O_RDONLY`、普通文件与只读权限（`mode & 0o222 == 0`），以 `MAP_PRIVATE | MAP_FIXED | PROT_READ` 映射进 aperture；
- **DMA 完成写回纳入脏页追踪**：设备向 guest RAM 写入完成序号时经由 `vm_memory::Bytes::write_slice`，确保进入软件 dirty bitmap，防止快照恢复出旧完成序号；
- **最小 Seccomp 放行**：保持 Firecracker 默认 seccomp 开启，仅向白名单增量放行 `mmap`（只读 `MAP_FIXED`）、`ioctl`（`KVM_IDAX_SOURCE` / `KVM_PREFAULT_MEMORY`）、`madvise`、`pread64`（读 `/proc/self/pagemap`）与 `fcntl(F_GETFL)`。

### 移植核心技术三：公共捕获入口重构与常驻 Guest Helper（防冻结死锁与快照错位）
- **为什么必须重构 `pause_to_dir()`？**
  原版 AgentENV 的 `pause_to_dir()` 会**先暂停 vCPU，再调用 `snapshot_to_dir()`**——如果沿用该顺序，guest 内的冻结、切根、页交接与空闲页报告将全部卡死。因此 M1 将 `pause`、`snapshot`、`fork` 统一收敛到重构后的公共捕获流程：
  1. **Guest 阶段（vCPU 运行中）**：`freeze`（分配事务 ID `tx`）→ `idax-native` 独占屏障封层、切 upper、发布新根 → VMM 绑定新 FD、guest 安装新根 → `eager=false` 局部策略下执行驻留页交接（`finally` 恢复 `eager=true`）→ 触发 `free_page_reporting`；
  2. **静止屏障与保存**：暂停 vCPU 并持设备互斥锁置 `quiesced=true`（阻止任何异步完成写回继续修改 RAM）→ 按既有顺序保存设备状态（含 `idax::State`）与 KVM 状态 → 在完全静止的内存视图上导出增量 RAM；
  3. **按语义收尾**：`pause` 保持暂停；`snapshot` 恢复父 VM、解冻并发布到 Repository；`fork` 恢复父 VM、解冻并直接基于受租约保护的产物并行派生子沙箱。
- **常驻 Guest Helper（`src/guest-helper`，VSOCK 端口 `10555`）**：
  - 静态编译（musl）并内置在只读 `/dev/vda` tools 盘中，运行状态保存在内存/tmpfs，启动时预打开 `/` FD、`/dev/idax-control` 和 `checkpoint_flush`，彻底消除冻结根文件系统时的自锁风险；
  - **严禁无条件“超时自动解冻”**：一旦冻结后发生连接断开或任何阶段报错，helper 立刻将当前事务标为 `valid=false` 且绝不自行解冻；broker 进入 `terminal=true`，AgentENV 收到 `SandboxCaptureError::terminal` 后停止该 VM 并清理半成品目录，杜绝“磁盘已封层但 RAM 未捕获却解冻继续写入”的一致性灾难；
  - **正确处理 Firecracker VSOCK 保存重置**：Firecracker 保存 VSOCK 时会向 guest（包括父 VM 和子 VM）注入 transport reset 断开旧连接；因此恢复解冻时，broker 重新建立连接后，必须显式调用 `restore-transaction` 核验 `tx` 与 `root_generation` 均匹配，才允许执行 `thaw(consistent=True)`。

### 移植核心技术四：无竞态的显式 `zeroed` 增量 RAM 导出（区分 `ZERO` 与 `HOLE`）
这是 Firecracker 移植中保证**内存收益与数据正确性兼得**的最关键设计（`src/firecracker/dirty_ranges.inc`）：
1. **双重风险**：
   - 在“步骤 1 末尾的 `free_page_reporting`”与“步骤 2 的 `vCPU 暂停`”之间，`fsfreeze` 并不阻止匿名页或网络缓冲被重新分配并写入；如果仅凭历史报告记录就把该页标为零，恢复后会发生静默数据丢失！
   - 在 AgentENV 的多层增量 RAM 快照（LSMT）中，省略范围（`HOLE`）语义是“继承父层旧页”，只有显式 `ZERO` 才能把交接释放出的旧文件缓存覆盖清零。
2. **三条件静止视图判定**：
   - `balloon` 丢弃页仅在 `GuestRegionMmapExt.discarded` 中记录为**候选位图**（绝不直接当结论）；
   - 在 vCPU 与设备完全静止后（`VmState::Paused`），`append_dirty_ranges()` 使用 `pread64` 读取 `/proc/self/pagemap`（不会触发缺页填充 PTE），对每一页同时核验三个条件：
     $$\text{zeroed} \iff \text{candidate} \;\land\; \neg(\text{kvm\_dirty} \lor \text{sw\_dirty}) \;\land\; (\text{PTE}_{[63:62]} == 0\text{，即既非 present 也非 swapped})$$
   - 满足三条件的页生成 `DirtyMemoryRange { zeroed: true }`，直接复用 OverlayBD 既有的 `SegmentMapping.zeroed`（无需发明新的 RAM 快照格式，恢复继续走合并后的 memory ublk + File backend）；不满足三条件的候选页一律保守地按普通数据导出并计入 `skipped_zero_pages`；非候选且未变脏的页省略为 `HOLE`。
   - **地址换算细节**：`image_offset` 仅按已挂载的普通 `GuestMemory` 区间累计长度，IDAX aperture 严格不参与累计。
   - **实证威力**：E4 消融表明该机制单独砍掉 **71.7%** RAM 增量文件体积与 **56.9%** 恢复后 PFN；P3 专项测试在报告后立刻重新分配写入 `32 MiB` 匿名内存，精准识别出 `2,304–2,608` 个“报告后复用页”并跳过写零，恢复后 100% 逐字节正确。

### 移植核心技术五：OCI 一次性物化、同盘 Hardlink Repository 与 FD 租约
- **一次性基础镜像物化（`src/storage/materialize.rs`）**：将 OCI LSMT 只读基础层一次性展开为 `4 KiB` 对齐的 native 正文与 radix 根（`root.json`），以有序的本地 `(path, dev, ino, size, mtime_ns)` 为缓存键缓存在 `runtime/native-cache/catalog.json`，确保同机所有沙箱共享同一组基础只读 `inode`。
- **同盘 Hardlink 硬约束（禁止静默复制）**：AgentENV 原生 `artifacts.rs` 在跨文件系统发布时会静默退回 copy fallback，这会改变 `inode` 从而悄无声息地破坏物理内存共享。`src/agentenv/idax.rs` 的 `publish_bundle()` 与 `broker.py` 的 `clone_bundle()` 严格使用 `os.link` / `std::fs::hard_link` 保持 `(st_dev, st_ino)`，跨盘直接返回 `EXDEV` 失败，绝不静默复制。
- **全来源 FD 租约（`NATIVE_LEASES`）**：在 `image/cache/service.rs` 的 `RuntimeArtifactSet` 生命周期钩子中接入 `pin_native` / `release_native`，为活动沙箱和保留快照引用的全部正文来源、radix 节点及旧 token 绑定持有打开的只读 FD，保证删除父沙箱绝不会让存活子沙箱或已发布快照失效。

### 移植核心技术六：M1.5 与 `fork_compact` 全链路加速及存储回收/合并闭环
1. **M1.5 捕获后恢复提速**：通过跨进程 `CLOCK_MONOTONIC` 时间线（`fork_timing.rs` + `fork_timing.py`）定位并修复两大恢复瓶颈——`IDAX_VSOCK_RECONNECT=fast`（20→250 ms 短退避，子 `resume/thaw` 由 `1132 → 109 ms`）与 `IDAX_RESTORE_PREFAULT_BYTES=131072`（`128 KiB` 同步预填预算，`child_load_window` 由 `258 → 8.7–11.2 ms`）。
2. **`fork_compact` 捕获路径提速（tools `0.1.0-idax.10`）**：
   - **消除 VSOCK 碎片写（`IDAX_GUEST_REPLY_BATCH=on`）**：`guest-helper` 先将 JSON 回复序列化到有界缓冲再单次 `write_all`，1,024 行回复的系统调用由 `26,632 次` 降至 `1 次`，Xarray `ranges` VSOCK 往返从 `83.8–253 ms` 骤降至 **`11.4 ms`**，`handoff` 压至 **`23.5 ms`**；
   - **来源批量合并与单线程并行准备（`IDAX_HANDOFF_BATCH=on`）**：`src/firecracker/idax.rs` 新增批量 `prepare-source-batch`（同来源相邻/重叠 hint 合并），`broker.py` 用至多一个待完成任务的普通线程与 guest `handoff` 并行，并合并三 JSON 落盘同步（`IDAX_BUNDLE_BATCH_SYNC=on`，6→4 次 `fsync`）及 1–8 ms 就绪退避（`IDAX_BROKER_READY_POLL=on`）。
3. **Firecracker/AgentENV 侧 Native BlockGC、退役绑定驱逐与 DAX 感知选择性 Compaction**：
   - **`src/agentenv/native_gc.rs`**：将 native bundle 生命周期与 RAM 祖先链解耦，独立维护受管目录的增量有界回收（默认 `budget=64`、`interval=1000 ms`，覆盖非候选目录项上限），只读 FD 持共享 `flock`，删除前验证目录身份、`O_NOFOLLOW` 打开、核对 `(dev, ino)` 并试锁非阻塞排他 `flock` 后 `unlink` + 批量目录 `fsync`；对退休目录并发销毁的 `ENOENT` 精确分类为 `already_removed`；
   - **`src/storage/shared_compact.rs`**：实现保护基础前缀（`protected_prefix`，含空盘/旧格式兼容）的**低存活率（`< 0.30` 且死空间 `≥ 32 MiB`）+ 槽位预算（默认 `24/24`）**双条件选择性后缀 Compaction，仅复制选中来源的可达物理 `4 KiB` 页（`O_DIRECT`）并原子发布新根，独立支持节点文件合并，300 代压测突破 256 槽位硬上限；
   - **`src/guest/native_drain.inc`**：在冻结态与根 `generation`/`epoch` 校验下，仅驱逐属于已退役来源的只读 XArray 共享条目（跳过 dirty/writeback、`VM_LOCKED` 与 TLB flush 后仍被真实 GUP pin 住的页面，绝不丢弃 `MAP_PRIVATE` 匿名 COW），随后 broker 自动对 `refs == 0` 的退役绑定调用 Firecracker `release` 并复用 aperture 空洞。
4. **`rust_broker` 进程内控制器、合并启动与 VSOCK 共享截止时间重连**：
   - **进程内 Rust Broker（`src/agentenv/{broker,broker_io,broker_capture}.rs`，默认 `IDAX_BROKER_IMPL=rust`，保留 `python` 对照开关）**：全部同步文件 I/O、`flock`/`fsync`、`SCM_RIGHTS` 与 VSOCK 事务运行在 `tokio::task::spawn_blocking` 中（绝不阻塞 Tokio worker），正常 `Runtime::call()` 直接走进程内调用，同时保留轻量 `idax-broker.sock` 诊断监听兼容既有 P2/P3/C1–C3 测试；所有临时 FD 与 `recvmsg` FD 均由 RAII `OwnedFd` 即时释放，确保 `native_server_fds() == 0`；并在 `Runtime::stop()` 引入 `quiesce` 消除与 `NativeBlockGC` 的结束竞态；
   - **单进程合并启动与管道就绪（`src/storage/combined.rs`，默认 `IDAX_NATIVE_COMBINED_START=on`）**：`idax-native native-serve-hybrid <DIR> <SIZE> --block-root <ROOT> [QUEUES] [--ready-fd 0]` 在同一 `native.lock` 生命周期内完成初始化（直写 `ioEngine=2`）并立即服务，经 `CLOEXEC` 管道映射到子进程 `fd 0` 回传就绪 JSON，消除二次 `exec` 与 `ublk.json` 轮询；
   - **VSOCK 共享截止时间重连**：修复原 `fast` 重连中 `handshake` 与 `status` 各自使用满额超时及 `20→40→80→160 ms` 指数悬崖，改为单次 attempt 共享截止时间 + 平坦短探测序列 `[15, 15, 20, 25, 35, 50, 100, 250] ms`（保留 30 秒总上限及仅重试只读 `status` 的安全契约），彻底消灭 180 ms 重连尾延迟。

---

## 5.3 两套实现形态全面对比

| 对比维度 | 独立文件系统原型（`idaxfs/`） | AgentENV 沙箱移植版（`IDAX_sandbox/`） |
| :--- | :--- | :--- |
| **VMM 底座** | QEMU `8.2.2` | Firecracker `1.15.1-patch-v1`（musl + seccomp） |
| **设备总线与容量** | PCI 设备（BAR0 128 KiB + BAR2 4 GiB） | Platform-MMIO（128 KiB 控制区 + 64 GiB 独立 GPA aperture，保持 `pci=off`） |
| **控制与 FD 传递** | QEMU QMP（`getfd` + `x-idax-*`） | 每沙箱内部 Unix Socket（JSON + `SCM_RIGHTS` + `prepare-source-batch`） |
| **Guest 交互通道** | 实验控制器直连 guest agent | 常驻静态 Guest Helper（只读 `/dev/vda`，tools `0.1.0-idax.10`，`AF_VSOCK :10555`，缓冲单次写 + 严格事务 ID） |
| **VM 内存快照链路** | QEMU 完整迁移快照 | 复用 AgentENV 增量 RAM LSMT + memory ublk + File Backend + **显式 `zeroed` 导出** |
| **恢复期预填上限** | 保留提示预填上限 `2 MiB` | M1.5 收口为整机同步预填上限 `128 KiB`（全部 hint 元数据完整恢复） |
| **版本回收与后缀合并** | 已实现有界 `BlockGC`（32 代零积压） | 已完整实现 **`NativeBlockGC` + Guest `native_drain.inc` + DAX 感知选择性后缀 Compaction**（12 代活链 native 空间收敛、300 代突破 256 槽位） |
| **定位与实验角色** | 核心文件系统机制探索、18 场景全策略矩阵、K1–K3 微基准与 KASAN/KCSAN 验证 | 真实生产沙箱接口兼容验证（P0–P4 / C1–C3）、M1.5、`fork_compact` 与 `rust_broker` 完整闭环评估（E1–E4、F1–F4、B1–B3） |

---

> **上一篇**：[第 4 章：设计取舍、系统局限与演进方向](04-tradeoffs-and-limitations.md) · **下一篇**：[第 6 章：实验设计（Evaluation Methodology）](06-evaluation-methodology.md)
