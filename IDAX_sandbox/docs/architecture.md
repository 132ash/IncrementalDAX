# M1 架构与代码落点

这里描述嵌套宿主上的同栈移植。当前应用对照的 A 使用上游构建，C 使用集成构建，配置差异见[评测手册](../../evaluation/workloads/runner/README.md)。

外部 `SandboxBackend` 方法、`aenv` 命令和 HTTP 请求/响应保持原样。配置中的 `firecracker.storage_mode` 选择 OverlayBD 或 IDAX，guest kernel、tools、Firecracker 和普通 RAM 快照链路由两侧共用。

```mermaid
flowchart LR
  A[aenv / HTTP] --> B[AgentENV FirecrackerSandbox]
  B --> C[Firecracker + Linux 6.19.9]
  B --> D[每沙箱 IDAX broker]
  D --> E[native upper / ublk]
  E --> F[ext4 /dev/vdb]
  D -->|SCM_RIGHTS| G[只读 source FD / 固定 GPA aperture]
  G --> C
  D -->|vsock| H[只读 tools 盘上的 guest helper]
  H --> F
  B --> I[既有增量 RAM LSMT / memory ublk / File backend]
```

## 设备与来源

[设备路线核对](device-route.md) 选择 Platform-MMIO。控制区为 `0xc0020000` 起的 128 KiB，使用 GSI 5，guest 通过 ACPI GSI API 取得实际 Linux IRQ。数据 aperture 从 `0x4000000000` 开始，容量 64 GiB，其中顶部 1 GiB 用于紧凑 mmap 窗口。它不属于普通 GuestMemory，不进入 virtio DMA 或 RAM 快照，也不交给 buddy allocator。

VMM 只预留一个连续只读 HVA 区域、使用一个固定只读 KVM memslot。broker 通过 Unix socket 的 SCM_RIGHTS 传递不可变来源 FD，绑定保存 device/inode/length、generation 和 token；来源使用 `MAP_PRIVATE | PROT_READ`。来源替换借助 mmap/MMU notifier/TLB 同步失效旧映射。guest 按需建立设备页描述，不为整个 64 GiB aperture 提前创建 struct page。

内置 `handoff_source_only`、`handoff_lazy_windows`：交接时只登记来源，临时设 `eager=false`，跳过父 VM 整段 EPT 预填；finally 恢复 `eager=true`。子 VM 在恢复 vCPU 前执行有界 restore-ready，单段不超过 128 KiB、总量不超过 16 MiB。未带入 sidecar、direct-PFN、singleflight。

## 捕获事务

公共 `pause_to_dir` 在暂停 vCPU **之前**完成 guest 工作，供 pause、snapshot、fork 共用：

1. helper 用预先打开的根目录 FD 执行 FIFREEZE，建立事务 ID。
2. native 后端持独占屏障排空 I/O，fsync 上层正文/索引，原位封层，切换独立 upper，发布 radix 根。
3. broker 注册新来源 FD，helper 关联新根，交接可处理的 clean order-0 folio，完成写保护及 TLB 同步。DMA pin、mlock 等不适合的页保留在普通 RAM。
4. guest free-page reporting 完成后暂停 vCPU。VMM 的 API 暂停循环阻止设备事件推进，IDAX worker 的互斥屏障阻止异步完成序号继续写 RAM。随后按原顺序保存设备状态和 KVM 状态，在静止视图上导出增量 RAM。
5. pause 保留暂停状态；snapshot/fork 恢复父 VM，helper 验证事务和根 generation 后显式解冻。保存 VSOCK 会注入 transport reset，因此恢复父、子 VM 时都重新连接 helper。

helper 不依赖可写根上的程序/日志/状态。连接断开或超时使冻结事务失效，不能继续发布产物；没有“超时自动解冻”。不能证明可恢复的失败返回 Terminal，停止 VM，删除未完成快照目录。三个故障测试分别覆盖封层前、切根后和设备/KVM 状态保存后的 RAM 导出失败。

## 常规集成的显式 RAM ZERO

交接在 [handoff_run](../../idaxfs/linux/idax/native_cache.c) 中移除旧 folio 并释放引用。页框随后可以被重用。只有 balloon 报告触发了成功的、按 4 KiB 对齐的匿名页丢弃，VMM 才记录候选位。私有文件映射必须先用匿名映射替换相应区间，避免重新读到父层的旧字节。

[导出器](../src/firecracker/dirty_ranges.inc)在暂停和设备屏障后同时核对 KVM dirty、VMM 软件 dirty 与 `/proc/self/pagemap`。present、swapped 或无法读取页表的候选页一律保存正文。对其余候选页，无脏位时仍可直接写 ZERO。

脏位覆盖整个采集代次，可能早于丢弃。带脏位时只对私有文件恢复区增加一个判据。该区间的候选位证明 `discard_range` 已通过 `MAP_FIXED` 将原映射替换为新的匿名私有映射。若此时页表项为空（只允许 VMA 的 soft-dirty 第 55 位），首次缺页只会读到零，可写 ZERO。判定过程不触页，原脏位保留以便重试。冷启动匿名区的脏页、被重用的驻留页以及证据不足的候选页仍保存正文并累计到 `skipped_zero_pages`。

使用现有 OverlayBD `SegmentMapping.zeroed`：ZERO 覆盖父层旧值，HOLE 继承父层。RAM image offset 是各 GuestMemory region 的累计长度，而不是裸 GPA；aperture 不参与累计。恢复仍使用合并后的 memory ublk 和原 File backend，没有另造 RAM 格式。

[实验 T](../../improvements/STATUS.md)还接受同步确认的旧页丢弃，仍需在暂停后核对页表。该路径要求已经写回并成功安装 DAX。原位接管 D 尚未实现。

## 来源寿命与本机 repository

OCI 基础镜像一次性物化为 native 正文和 4 KiB radix 索引，缓存键使用受管文件路径、device/inode/size/mtime；没有新增文件内容哈希门禁。初始根关联发布文件记录数为 0。

快照元数据包含根、全部 radix 节点、正文来源以及旧 token 仍引用的 binding。repository 发布与每个恢复分支都为来源建立独立 hardlink，保持同一 inode。`RuntimeArtifactSet` 的 hold/release 同时管理这些来源的打开 FD，子 VM/native 进程另外持有自己的 FD。删除父沙箱不会使子分支来源失效。EXDEV 直接失败，不走既有 OverlayBD 的 copy fallback。

正文块 I/O 使用 O_DIRECT；source mmap FD 是只读页缓存访问，两者职责不同。metadata/index 保持 buffered。两侧 ublk 均声明 volatile write cache、不声明原生 FUA，块层以 pre/post-FLUSH 实现持久写语义；native 还处理显式 FUA。FLUSH 会执行同步，IDAX 捕获额外持排空屏障。

## 源码索引

| 位置 | 职责 |
| --- | --- |
| `src/firecracker/idax.rs` | MMIO 设备、FD binding、单 memslot aperture、窗口、source hint、保存/恢复 |
| `scripts/apply-firecracker.py` | DeviceManager、boot/restore、pause/resume、seccomp、IA32_XSS/XFD 状态集成 |
| `scripts/firecracker_memory.py`, `src/firecracker/dirty_ranges.inc` | 丢弃候选记录、最终 ZERO 判定与内存回归测试 |
| `src/guest-platform.inc`, `scripts/apply-guest.py` | 保留 PCI 驱动功能的发现层拆分、platform 设备/GSI/aperture |
| `src/guest-helper/src/main.rs` | 常驻 vsock 控制、冻结事务、根关联、交接、report、诊断 mmap |
| `src/storage/main.rs` | 复用当前 `idaxfs/src/bin/support/native.rs`，避免 server workspace 依赖循环 |
| `src/storage/materialize.rs` | OCI LSMT 基础层到 native radix 根的一次性转换 |
| `scripts/broker.py`, `scripts/control.py` | 每沙箱 native 生命周期、FD 传递、捕获事务与分支 hardlink |
| `src/agentenv/idax.rs` | 内部配置、broker runtime、repository bundle 校验/发布、来源租约 |
| `scripts/apply-agentenv.py`, `scripts/agentenv_p3.py` | 新建/捕获/恢复及 POSIX repository 集成，不改外部接口 |
| `tests/p0.py`–`tests/p4.py` | CLI 生命周期、PFN 链路、故障边界与真实任务对照 |
| `scripts/observe.py`, `src/measure/` | 暂停采样、PFN 并集、cgroup、guest 文件缓存和工具时间 |

所有生成的 vendor 改动都可由这些源文件和脚本重建；`patches/` 用于审查集成位置。M1 依赖原仓库当前工作树中的 IDAX 存储和内核实现，不是脱离原仓库的独立发布包。
