# 04. 次要工程优化、被否决方案与设计权衡（论文 §4 Implementation & §6 Discussion）

> **本章定位**：严格与第 03 章的“主要核心机制”解耦。这里收录的优化属于 **次要工程优化（Secondary Optimizations）**——即使关闭它们，IncrementalDAX 的增量共享正确性与核心内存收益依然完全成立，但**端到端分叉时延与控制面开销会明显劣化**。
>
> 在写论文时，本章内容适合放入 **§4 Implementation & Optimizations** 与 **§6 Discussion / Limitations**，既展现扎实的剖面驱动工程功底，又避免稀释 §3 System Design 的核心机制洞察。

---

## 1. 四项重点次要工程优化（把三子 Fork 从慢 3.4× 压到追平并反超基线）

第一版移植（M1）跑通四大核心机制后，已经交付约 37% 的内存节省，但三子并发 Fork 耗时是原版 OverlayBD 的 **2.66×–3.41×**（Xarray early `2,213 ms` / late `2,816 ms`）。以下四项次要工程优化均由跨进程 `CLOCK_MONOTONIC` 时间线剖面直接驱动：

![次要工程优化对三子 Fork 时延的逐级削减](./figures/fig8_fork_opt_waterfall.png)

### 次要优化一：分阶段 EPT 页表预填策略（Round 2/3 & M1.5）
- **瓶颈定位**：
  1. 交接阶段：父 VM 上同步为新来源和紧凑窗口预填 KVM 二级页表（EPT）独占了窗口处理时间的 **98.1%**（`49.4 / 50.4 ms`），并连带拖慢 Guest RCU 等待（`61.1 ms`）；
  2. 恢复阶段：Firecracker M1 恢复时同步预填预算为 `16 MiB`，单次同步缺页消耗 `189–195 ms` 乃至 **`1.38 s`** 的长尾。
- **为什么不是简单“全部关掉”？** 实验证明全局关闭紧凑窗口预填（`window_eager_prefault=false`）会导致 K2 冷 `mmap` 延迟从 `0.35 s` 暴涨至 `1.42 s`（退化 **4×**）！
- **分阶段收口方案**：
  1. **运行期保持即时预填**（`window_eager_prefault=true`）：保住冷 `mmap` 应用延迟；
  2. **交接期临时关闭父预填**（`handoff_source_only=true` + `handoff_lazy_windows=true`）：交接时仅对新来源提交 `MADV_WILLNEED` 预读，并临时切换窗口策略为 `eager=false`（`finally` 无条件恢复 `true`）；
  3. **恢复期收窄为有界 `128 KiB` 预填 + Host KVM 邻页预映射**：完整恢复全部 4,096 区间热区元数据，但把同步 EPT 预填预算从 `16 MiB` 压到 `128 KiB`（`IDAX_RESTORE_PREFAULT_BYTES=131072`），其余交由 Host KVM `RET_PF_FIXED` 自适应邻页映射（`16→64→512` 页，密度阈值 `64 KiB`）。
- **代码落点**：`idaxfs/linux/host-kvm/kvm-source-mapping.patch`、`src/firecracker/idax.rs`、`broker_capture.rs`。
- **量化收益**：Xarray/BPO 交接耗时 `98.1 → 26.4 ms`（**−73.1%**），Guest RCU 等待 `61.1 → 2.4 ms`；Firecracker 子沙箱 `child_load_window` 从 `258 → 8.7–11.2 ms`，彻底消灭秒级恢复长尾。

### 次要优化二：Guest/Host 控制面协议批处理与同步合并（`fork_compact`）
- **瓶颈定位**：M1.5 之后，`handoff_ns` 仍高达 `97–492 ms`。精细计时发现内核 ioctl 仅耗时 `4.56 ms`，真正元凶是 **`guest-helper` 直接向 VSOCK 逐行格式化输出 JSON，1,024 行回复触发了 `26,632` 次碎片 `write()` 系统调用**，单次 `ranges` 往返就耗费 `253 ms`；此外在 4,096 个小文件密集场景下，逐个发送来源准备 RPC 触发 `4,104` 次往返。
- **优化实现**：
  1. **`IDAX_GUEST_REPLY_BATCH=on`**（`src/guest-helper/src/main.rs`）：helper 先序列化到有界内存缓冲，再单次 `write_all` 发出（`26,632 → 1` 次系统调用）；
  2. **`IDAX_HANDOFF_BATCH=on`**（`src/firecracker/idax.rs` + `broker_capture.rs`）：新增批量 `prepare-source-batch`（同来源相邻/重叠区间合并），用至多一个工作线程与 Guest 交接并行，`ranges` 批次上限提至 `1,024` 行；
  3. **`IDAX_BUNDLE_BATCH_SYNC=on` + `IDAX_BROKER_READY_POLL=on`**：合并三份元数据 JSON 落盘同步（`6 → 4` 次 `fsync`），就绪轮询改为 `1–8 ms` 退避。
- **量化收益**：仅 `REPLY_BATCH` 一项即将 Xarray `handoff` 从 `255.3` 压至 **`28.5 ms`**（`ranges` VSOCK 往返 `253 → 11.4 ms`）；4,096 小文件高密度负载中来源 RPC 由 `4,104 → 9` 次，端到端 fork 加速 **18.48%**。

### 次要优化三：进程内 Rust Broker + 单进程合并启动（`rust_broker`）
- **瓶颈定位**：原版 `broker.py` 为每个沙箱独立启动一个 Python 子进程，带来 `~102–114 ms`（early）/ `~56–58 ms`（late）冷启动开销（`broker_process_start` 占 `136–160 ms`，其中真实初始化仅 `34–37 ms`），且 4 并发额外常驻 4 个 Python 解释器进程内存；同时 `idax-native` 启动需要二次 `exec` 与轮询 `ublk.json`。
- **优化实现**：
  1. **进程内 Rust Broker（`IDAX_BROKER_IMPL=rust`）**：在 `src/agentenv/{broker,broker_io,broker_capture}.rs` 中将控制器下沉为 AgentENV 进程内模块；同步文件 I/O、`flock`/`fsync`、`SCM_RIGHTS` 与 VSOCK 事务均通过 `tokio::task::spawn_blocking` 执行，绝不阻塞异步运行时；RAII `OwnedFd` 保证 `native_server_fds() == 0`；保留轻量 `idax-broker.sock` 诊断监听兼容既有测试，并保留 `IDAX_BROKER_IMPL=python` 对照开关；
  2. **合并启动与管道就绪（`IDAX_NATIVE_COMBINED_START=on`）**：`idax-native native-serve-hybrid DIR SIZE --block-root ROOT --ready-fd 0`（`src/storage/combined.rs`）在同一 `native.lock` 生命周期内完成初始化并直写 `ioEngine=2` 进入服务，通过 `CLOEXEC` 管道映射到子进程 `fd 0` 回传就绪 JSON，消除二次 `exec` 与轮询。
- **量化收益**：`broker` 内部启动从 `136–160 ms` 压至 **`29–36 ms`**；移除 4 个 Python 进程后，三仓库总 PFN 与内存时间积分进一步净降。

### 次要优化四：VSOCK 共享截止时间平坦重连（M1.5 + `rust_broker` B1-vsock）
- **瓶颈定位**：Firecracker 保存 VSOCK 状态时会向 Guest（父 VM 与子 VM）注入 transport reset 断开旧连接。恢复重连时，首次连接可能收到 transport ACK 却在重置队列中丢失 `status` 回复：
  1. M1 阶段傻等 **1 秒超时 + 50 ms 固定休眠**，占捕获后差距的 `83%–97%`；
  2. M1.5 改成 `20→40→80→160 ms` 指数退避后，仍存在 `handshake` 与 `status` 各自拿一份满额超时的隐藏问题，单次 `attempt 3` 即可消耗 `102 ms`、整段重连出现 **`181 ms` 悬崖**。
- **优化实现**：改为**单次 attempt 共享截止时间 + 平坦短探测序列 `[15, 15, 20, 25, 35, 50, 100, 250] ms`**（保留 30 秒总上限与握手失败立即关闭 socket 防泄漏；**严格只允许重试只读 `status`，绝不重试 `restore-transaction` 或 `thaw` 变更类事务**）。
- **量化收益**：消除 180 ms 重连尾延迟，B1-vsock 四组 `early fork` 全部快于 Python（**−4.3% 至 −16.4%**），Xarray `early` 两组均追平/反超 OverlayBD，Sphinx `late` 正式反超 OverlayBD。

---

## 2. Firecracker 平台特有适配（不改机制，只解决底座兼容）

写论文 §4 Implementation 时，可以简短带过这 4 项面向 Firecracker + Linux 6.19 的底层适配工作（详见 [05-implementation-overview.md](../design/05-implementation-overview.md#L60-L80)）：
1. **选择 Platform-MMIO 而非 PCI**：核查 Firecracker `pci_mngr.rs` 发现其仅支持 virtio PCI、不支持大 64-bit 非 virtio BAR 与非 MSI-X IRQ，因此两侧统一保持 `pci=off`，以 Platform-MMIO（`128 KiB` 控制区 + 高地址 `64 GiB` 独立只读 KVM memslot）暴露设备；
2. **ACPI GSI → Linux IRQ 翻译**：`idax_platform_probe()` 调用 `acpi_register_gsi()` 获取真实 IRQ，并校验 `region_intersects(..., IORESOURCE_SYSTEM_RAM) == REGION_DISJOINT` 防止 aperture 误入伙伴系统；
3. **补齐 Linux 6.19 `xstate` MSR 白名单**：在 Firecracker `msr.rs` 补齐 `IA32_XSS`（`0x0da0`）与 `IA32_XFD`/`IA32_XFD_ERR`（`0x01c4`），修复恢复时的 `XRSTORS #GP`；
4. **最小 Seccomp 放行**：保持默认 seccomp 开启，仅增量放行只读 `MAP_FIXED` `mmap`、`KVM_IDAX_SOURCE`/`KVM_PREFAULT_MEMORY` `ioctl`、`madvise`、`pread64` 与 `fcntl(F_GETFL)`。

---

## 3. 四个实证否决的“反直觉”负优化（论文 Discussion 亮点）

顶级系统论文非常看重“**不仅展示什么有效，还用数据说明哪些看似合理的优化实际有害**”：

| 候选优化 | 最初直觉 | 实测结果（为何果断否决） |
| :--- | :--- | :--- |
| **1. 全局关闭紧凑窗口预填** (`window_eager_prefault=false`) | 既然交接期预填占 98% 耗时，干脆全局按需缺页？ | K2 冷 `mmap` 从 `290–360 ms` 暴跌至 **`1,418.9 ms`（4× 退化）**，紧凑窗口缺页激增 16–27 倍。证明必须“运行期保预填、仅交接期暂缓”。 |
| **2. 提前填充来源 PTE** (`MADV_POPULATE_READ`) | 剖面发现高并发首次读在宿主机 `__filemap_add_folio` 有锁争用（65%–81%），提前 populate 能否消争用？ | Sphinx / Xarray GRPO 工具 CPU 反而恶化 **`+14.0%` / `+7.6%`**，说明预填引入了大量无用冷页读与锁开销，立刻回退移除。 |
| **3. 冻结前提前 `sync`** (`IDAX_PRE_FREEZE_SYNC=on`) | `FIFREEZE` 刷盘慢，提前 `sync` 能否缩短冻结停顿？ | 仅仅把 `123 ms` 等待移到冻结前，端到端 fork 总时延反而升至 `937.9 ms`，默认关闭。 |
| **4. 增大 `ublk` 多队列** (`IDAX_NATIVE_QUEUES=2`) | 给私有块设备加队列能否提速刷盘？ | `FIFREEZE` 反而恶化至 `238.1 ms`，小规模随机元数据写下多队列协调反而增开销，默认保持 1 队列。 |

---

## 4. 架构级核心权衡（Tradeoffs）与当前诚实边界

### 六大核心权衡速查表

| 机制选择 | 换得的核心收益 | 付出的明确代价 |
| :--- | :--- | :--- |
| **复用 `ext4` + 页级混合缓存** | 100% POSIX 兼容、镜像零修改、改 1 页仍共享 99%+ | 读路径多一级 `ext4` 逻辑块查询；`<4 KiB`、空洞与锁定页回退常规缓存 |
| **按需 4 KiB Radix 块索引** | 启动发布 `0` 记录，冷文件零常驻开销 | 首次访问文件需查树建映射（稀疏访问极划算，全盘线性首扫略升 CPU） |
| **短期 `read` + 1 GiB 紧凑 `mmap`** | 7 VM 元数据降 **98.75%**（`280→3.5 MiB`） | `read` 仍拷一次至用户态；4 KiB 紧凑打包削弱 2 MiB 大页连续性，冷 `mmap` 增窗口管理开销 |
| **分支交接 + 显式 `ZERO` RAM** | 增量 RAM 快照 **−71.7%**、save **−68.6%**、snapshot 快 **20%–48%** | 首次早期分叉多 `FIFREEZE` 刷盘与交接固定成本；不确定复用页保守保留 |
| **DAX 感知选择性后缀合并** | 热页 **0 重复**、拷贝少 **1,427×**、12 代磁盘 **−83.0%** | 触发合并单代增 `11–16 ms` 停顿；极端槽位预算（如 4）下搬运量升至 `~49 MiB` |
| **同盘 Hardlink + 单机有界 GC** | 严格保真 `(st_dev, st_ino)` 绝无假共享，单步 GC `0.61 ms` | 跨文件系统返回 `EXDEV`，暂不支持跨机热迁移与多控制器共享仓库 |

### 四条诚实边界（直接对应论文 §6 Limitations & Future Work）
1. **超长单链下整机 PFN 仍受 AgentENV 原有增量 RAM 快照祖先链影响**：选择性合并已使 12–300 代的 **native 磁盘与正文共享 PFN 完全收敛**（稳定在 `65.7 / 45.5 MiB`），但 AgentENV 原有的增量 VM RAM 快照链（`retired_ram_backing_pfn`）尚未同步做后端合并，12 代线性链下仍会从 `168` 增至 `1,112 MiB`。
2. **小内存仓库的首次早期分叉仍有约 80 ms 差距**：在基础内存较大的 Xarray 上，早/晚期分叉均已追平或反超 OverlayBD；但在基础内存较小的 Sphinx/Prettier 上，叠加 `FIFREEZE` 刷盘与 AgentENV 上游冷态 `start_resume` 附加盘/调度排队（连 OverlayBD 亦耗 `74–121 ms`），首次早期分叉仍慢 **`+13.9%–14.8%`（`+83–86 ms`）**。
3. **全栈侵入式部署前提**：需要配套修改 Guest Linux（6.19.9）、Host KVM 与定制 VMM，当前未接入 AgentENV 热池（pool）、DAMON、附加盘（`snapshot_volumes`）与 `aarch64`。
4. **并发饱和密度待测**：当前端到端扩展实验（E2）测至 `N = 7` 并发，尚未压测到宿主机内存打满（16–64+ 并发）的饱和密度上限。

---

> **上一篇**：[03. 四大主要核心机制详解](./03-primary-mechanisms.md) · **下一篇**：[05. 论文写作蓝图与全量实验证据索引](./05-paper-writing-blueprint.md)
