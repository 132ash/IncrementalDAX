# 实现与源码地图

[文件系统](../../idaxfs/README.md)实现可独立验证的存储和 guest 内核路径。[集成目录](../../IDAX_sandbox/README.md)把它们接入 AgentENV 与 Firecracker。上游 A 用于采样，评测表中的 I 对应执行器的 C 路。S 和 D 的定义及实际对照见 [C4 四路 BPO](../evaluation/README.md#c4-四路-bpo)。

## 默认构建的源码路径

核对 `standard-kvm-batched-report` 时，同时看通用驱动和构建器应用的补丁。评测内核在独立源码树逐级派生，直接打开基础 `native_cache.c` 看不到全部行为。

| 要追踪的动作 | 从哪里读代码 | 需要区分的行为 |
| --- | --- | --- |
| 选择构建和交接模式 | [默认值](../../evaluation/workloads/runner/backends.py) → [按臂选择配置](../../evaluation/workloads/runner/host.py) → [回放策略](../../evaluation/workloads/runner/run.py) | 无显式版本的新 C 路使用 indexed。原正式 S、D、I 共用固定的 clear 构建 |
| 读取封存文件和复制源 | [块来源](../../idaxfs/linux/idax/native_block.inc) → [共享读补丁](../../idaxfs/linux/idax/standard-kvm/shared-reads.patch) | 文件到管道的读取经 `copy_splice_read` 进入 `read_iter`。管道传输页、目标文件页和普通源页分别计数 |
| 自动预读和尾页 | [恢复 Linux 自动预读](../../evaluation/setup/native_ra_build.py) → [精简查询与尾页读取](../../idaxfs/linux/idax/standard-kvm/light-read.patch) | 保留显式预读的来源检查。合格的封存尾页只复制 EOF 以内的字节，遇修改、版本变化或已有普通页时走相应回退路径 |
| 向宿主归还空闲块 | [保存](../../idaxfs/linux/idax/standard-kvm/free-report.patch) → [运行时](../../idaxfs/linux/idax/standard-kvm/live-report.patch) → [合并间隔](../../idaxfs/linux/idax/standard-kvm/batched-report.patch) | 首次 indexed 非清除保存后，后台报告也可处理低阶空闲块。沿用 Linux 的 2 秒延迟 |
| 验证实际效果 | [guest 读回](../../evaluation/workloads/runner/vm/damon.py) → [C4 分支与窗口核算](../../evaluation/test1-e2e/c4/scripts/readahead.py) | 对照整组峰值、末波匿名与文件内存，另用[双 VM 样例](../../improvements/dax-readahead/results/ACCEPTANCE.md#默认配置与回退)核验物理共享 |

## 与原生 AgentENV 的差异

按[上游来源锁](../../IDAX_sandbox/config/agentenv-fair.lock.json)准备源码后，在 `IDAX_sandbox/vendor/agentenv-upstream/storage/overlaybd/src/image/image_file.rs` 查 `create_snapshot_and_restack`。它调用 `close_seal_and_reopen` 封存当前私有层，将封存层加入只读层，再准备新的私有层。原生系统已经能让子沙箱共用磁盘历史。缺页时，子沙箱仍可能在各自的 guest RAM 中重新缓存同一文件页。

| 时机 | 上游 A | IDAX 的实现与检查点 |
| --- | --- | --- |
| 子沙箱读取同一历史块 | guest 通过块设备取回数据，形成自己的缓存页 | [原位封层及增量索引](../../idaxfs/dependencies/agentenv.patch#L609-L676)保留正文身份。[guest 解析](../../idaxfs/linux/idax/native_block.inc)核对版本、偏移和私有覆盖范围，再由 [VMM](../../IDAX_sandbox/src/firecracker/idax.rs)建立只读映射 |
| 修改并保存下一代 | 私有写入进入各自的可写层，磁盘与 RAM 分别保存 | [写入路径](../../idaxfs/linux/idax/native_cache.c)按页私有化。[捕获事务](../../IDAX_sandbox/src/agentenv/broker_capture.rs)在写回、封层和确认新根后交接合格驻留页。[暂停后重验](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc)决定 RAM 的正文、显式零值或继承 |
| 剪枝和整理历史 | 保留仍可恢复的磁盘层及 RAM 依赖 | [选择性压实](../../IDAX_sandbox/src/storage/shared_compact.rs)保留未选来源的 inode 与偏移。[退役绑定](../../IDAX_sandbox/src/guest/native_drain.inc)和[文件租约](../../IDAX_sandbox/src/agentenv/native_gc.rs)分别保护映射与后备文件 |

RAM 快照可以复用捕获时已有的内存状态。文件页被驱逐后，重读还要依靠文件偏移到封存来源的映射。按需映射与主动交接的作用可用[历史 S、M、C 对照](../design/08-paper-narrative.md#共享能否重建重建后能省下什么)区分。

## 1. 源码与构建边界

[准备脚本](../../IDAX_sandbox/scripts/prepare.py)分别生成上游和集成源码树。独立文件系统的 `idaxfs/vendor/agentenv` 只应用存储补丁。构建产物独立维护，运行前按[评测构建](../../evaluation/setup/README.md)核对实际安装。

## 2. 独立文件系统 `idaxfs/` 源码地图

### 2.1 Guest 内核驱动与内核补丁（`idaxfs/linux/`）
执行 `idaxfs/linux/idax/prepare.py` 后，以下文件被复制到内核源码 `drivers/block/idax/` 并以 `obj-y` 内置编译进 Linux `6.19.9`：

| 文件路径 | 职责与核心功能 |
| :--- | :--- |
| [native_cache.c](../../idaxfs/linux/idax/native_cache.c) / [native_cache.h](../../idaxfs/linux/idax/native_cache.h) | Native 混合页缓存核心：统一管理普通 folio 与共享范围，包含 `write_begin`/`mkwrite` 写时私有化、统计 ioctl，并通过 `#include` 汇总各 `.inc` 子模块 |
| [native_block.inc](../../idaxfs/linux/idax/native_block.inc) | `IDAX_NATIVE_BLOCK_ROOT` 根事务管理、`IDAXBLK1` 4 KiB radix 树按需遍历、`mutable_mask` 二分过滤与相邻区间合并 |
| [native_catalog.inc](../../idaxfs/linux/idax/native_catalog.inc) / [native_ranges.inc](../../idaxfs/linux/idax/native_ranges.inc) | 挂载级目录管理、per-inode 解析缓存、XArray 活跃标记（`DIRTY`/`ACCESSED`/`RESIDENT`）与 `(ino, page, epoch)` 游标枚举、64 页批次交接 |
| [native_window.inc](../../idaxfs/linux/idax/native_window.inc) | 顶部 `1 GiB` 紧凑 `mmap` 窗口（`genalloc` 4 KiB 别名分配）与 `IDAX_REG_WINDOW` 同步 DMA 交互 |
| [native_short_read.inc](../../idaxfs/linux/idax/native_short_read.inc) / [native_tail.inc](../../idaxfs/linux/idax/native_tail.inc) | `< 512 KiB` 单来源小文件短期 `read` 窗口与 `tail_read` EOF 尾页复制/发布 |
| [native_density.inc](../../idaxfs/linux/idax/native_density.inc) / [native_read.inc](../../idaxfs/linux/idax/native_read.inc) | 来源读取窗口缓存与密度统计 |
| [page_map.c](../../idaxfs/linux/idax/page_map.c) / [page_map.h](../../idaxfs/linux/idax/page_map.h) | 按需 2 MiB `dev_pagemap` 登记与释放（`lazy_memmap`），避免整段 aperture 提前分配 `struct page` |
| [idax.c](../../idaxfs/linux/idax/idax.c) / [protocol.h](../../idaxfs/linux/idax/protocol.h) / [uapi.h](../../idaxfs/linux/idax/uapi.h) / [view.h](../../idaxfs/linux/idax/view.h) | PCI 设备驱动（`0x1b36:0x0015`）、`/dev/idax-control` misc 设备注册、MMIO 寄存器 ABI 与全部用户态 ioctl 定义 |
| `upper.c`、`checkpoint.c`、`handoff.c`、`ready.c`、`stage.c`、`pool.c`、`mmap.c` | 早期 A9–P20 视图/写池路径（保留用于兼容与单测；活跃主路径在 `native_*`） |
| `native_reclaim.inc`、`native_sidecar.inc` | 树内保留的未接线实验代码（默认不参与生产构建） |

**核心内核与 KVM 补丁**：
- `idaxfs/linux/patches/linux-build.patch`：Kconfig 与 Makefile 集成；
- `idaxfs/linux/patches/linux-filesystem.patch`：`ext4_idax_map` 与 VFS/`ext4`/JBD2 挂钩；
- `idaxfs/linux/patches/linux-memory.patch`：`mm/filemap.c`、`mm/memory.c`、`mm/truncate.c` 混合页缓存挂钩与 `mm/page_reporting.c` 的 `checkpoint_flush`；
- [kvm-source-mapping.patch](../../idaxfs/linux/host-kvm/kvm-source-mapping.patch) + [idax_hints.h](../../idaxfs/linux/host-kvm/idax_hints.h)：Host KVM `KVM_IDAX_SOURCE` ioctl、邻页预映射与 4,096 区间有界红黑树提示缓存。

### 2.2 QEMU 设备与 Python 控制器（`idaxfs/linux/qemu/`）

| 文件路径 | 职责与核心功能 |
| :--- | :--- |
| [idax.c](../../idaxfs/linux/qemu/idax.c) + [native_window.inc](../../idaxfs/linux/qemu/native_window.inc) + [native_hints.inc](../../idaxfs/linux/qemu/native_hints.inc) | QEMU `incremental-dax` PCI 设备：BAR0/BAR2、1,024 槽位绑定表、紧凑窗口映射与 `window_eager_prefault` 策略、封存 `memfd` 预填与保留提示恢复 |
| [idax.json](../../idaxfs/linux/qemu/idax.json) / [lightweight-features.json](../../idaxfs/linux/qemu/lightweight-features.json) | 全部 `x-idax-*` QAPI 定义与 Round 3 默认特性开关清单 |
| [native_catalog.py](../../idaxfs/linux/qemu/native_catalog.py) / [native_block.py](../../idaxfs/linux/qemu/native_block.py) | 控制器核心：`block-root` 下发、`NativeCatalog.handoff()` 策略作用域（`try/finally` 切换 `eager`）与并行来源准备 |
| [native_block_gc.py](../../idaxfs/linux/qemu/native_block_gc.py) | 单会话有界 `BlockGC`（保护 active / retained / guest_roots，每轮 `≤ 64` 候选，inode 核对 + `flock`） |
| [native_memory.py](../../idaxfs/linux/qemu/native_memory.py) / [bindings.py](../../idaxfs/linux/qemu/bindings.py) / [qmp.py](../../idaxfs/linux/qemu/qmp.py) | VM 状态保存/恢复、QMP 客户端与 aperture 绑定槽位分配器 |

### 2.3 Rust 存储服务与依赖补丁（`idaxfs/src/` & `idaxfs/dependencies/`）
- **核心二进制**：
  - [idax-overlaybd.rs](../../idaxfs/src/bin/idax-overlaybd.rs) + [native.rs](../../idaxfs/src/bin/support/native.rs) + [native_sources.rs](../../idaxfs/src/bin/support/native_sources.rs)：每沙箱 `ublk` 块后端，实现 `O_DIRECT`、`RwLock` 读写/FLUSH 屏障、原位封层与 4 KiB radix 索引发布；
  - `idax-control.rs`、`idax-prepare.rs`：早期视图控制与后台准备工具。
- **核心库模块（`idaxfs/src/`）**：`catalog.rs`、`view.rs`、`index_store.rs`、`sources.rs`、`shared_pages.rs`、`writable.rs`、`checkpoint.rs`、`publication.rs`、`branch.rs`、`repository.rs`、`overlay_upper.rs`、`durable.rs`。
- **AgentENV OverlayBD 底层扩展（`idaxfs/dependencies/agentenv.patch`）**：向 `idaxfs/vendor/agentenv/storage/overlaybd` 注入 `shared_index.rs`（`IDAXBLK1` radix 树与 CoW 更新）、`native_index.rs`、`native_snapshot.rs`、`local_resident.rs` 与持久 `O_DIRECT`/`FLUSH` 支持。

### 2.4 测试与性能评估框架（`idaxfs/tests/`、`performance/`、`benchmarks/`）
- `idaxfs/tests/`：`unit/`（68 项 Python 单测）、`rust/`（14 组 Rust 集成测试）、`guest/`（8 组 L2 guest 验证套件）、`host/`（`idax_hints_test.c` 等）。
- `idaxfs/performance/scripts/`：`core_agent_suite.py`（18 场景与 Canary 主调度器）、`rl_rollout.py`（GRPO/BPO/TVCache 调度引擎）、`demand_fanout_lab.py`（集成与 KASAN 验证）、`lightweight_k{1,2,3}.py`（微基准）、`core_agent_{report,plot,document,current}.py`（数据汇总与绘图）、`tests/`（141 项单测）。
- `idaxfs/benchmarks/support/`：`cpu_profile.py`、`window_profile.py`、`agent_cache.py`、`agent_io.py`、`host_pages.py` 等可复用探针与采样辅助库。

---

## 3. AgentENV / Firecracker 移植版 `IDAX_sandbox/` 源码地图

`IDAX_sandbox/src/` 存放集成代码，`scripts/` 负责准备源码、构建、配置和历史实验。[统一评测](../../evaluation/workloads/runner/README.md)在原版 AgentENV（A）上采样，回放时显式选择运行臂。下表路径相对于 `IDAX_sandbox/`。

### 3.1 核心新增模块（`IDAX_sandbox/src/`）

| 源文件路径 | 拷贝/注入目标 | 核心职责 |
| :--- | :--- | :--- |
| [src/firecracker/idax.rs](../../IDAX_sandbox/src/firecracker/idax.rs) | `vendor/firecracker/src/vmm/src/devices/idax.rs` | Platform-MMIO 设备、只读 KVM 内存槽、`SCM_RIGHTS` Unix 控制 socket（含 `prepare-source-batch` 与轻量绑定查询）、紧凑窗口、source-hints、有界 `restore-ready` 预填、退役槽位释放与设备快照序列化 |
| [src/firecracker/dirty_ranges.inc](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc) | 注入 Firecracker `vstate/memory.rs` | 暂停静止屏障上的三条件显式 `ZERO` 判定（`discarded` 候选 + KVM/软件 dirty + `/proc/self/pagemap` `pread64`）与 `image_offset` 累计 |
| [src/guest-platform.inc](../../IDAX_sandbox/src/guest-platform.inc) + [src/guest/native_drain.inc](../../IDAX_sandbox/src/guest/native_drain.inc) | `vendor/linux/drivers/block/idax/` | `idax_mmio=` 启动参数解析、`region_intersects` 冲突防护、`acpi_register_gsi` 翻译；以及 `native_drain.inc` 退役绑定窗口/映射安全排空（遇真实 GUP pin 保守保留） |
| [src/guest-helper/src/main.rs](../../IDAX_sandbox/src/guest-helper/src/main.rs) | 静态 musl 二进制放在 `build/integrated/tools.ext4` 顶层 | 常驻 VSOCK（`:10555`）助手支持预打开 FD、冻结事务（禁自动解冻）、`restore-transaction`、根安装、游标枚举、交接、**有界缓冲单次 `write_all` 回复批写**、`report-free` 与诊断 `mmap`/页复用/`vmsplice` GUP pin 探针 |
| [src/storage/main.rs](../../IDAX_sandbox/src/storage/main.rs) + [materialize.rs](../../IDAX_sandbox/src/storage/materialize.rs) + [shared_compact.rs](../../IDAX_sandbox/src/storage/shared_compact.rs) + [combined.rs](../../IDAX_sandbox/src/storage/combined.rs) + [compact_tests.rs](../../IDAX_sandbox/src/storage/compact_tests.rs) + [native_combined_tests.rs](../../IDAX_sandbox/src/storage/native_combined_tests.rs) | 编译为独立 `build/integrated/cargo/release/idax-native`（并集成至 `vendor/agentenv/storage/overlaybd`） | 复用 `idaxfs/src/bin/support/native.rs`（经 `scripts/native_runtime.py` 生成），强制 `O_DIRECT`，实现 OCI LSMT 物化、**单进程 `native-serve-hybrid --ready-fd` 合并启动**、**DAX 感知选择性/全后缀 Compaction** 及配套的存储、GC 和 Broker 单元测试 |
| [src/agentenv/idax.rs](../../IDAX_sandbox/src/agentenv/idax.rs) + [broker.rs](../../IDAX_sandbox/src/agentenv/broker.rs) + [broker_io.rs](../../IDAX_sandbox/src/agentenv/broker_io.rs) + [broker_capture.rs](../../IDAX_sandbox/src/agentenv/broker_capture.rs) + [native_gc.rs](../../IDAX_sandbox/src/agentenv/native_gc.rs) + [fork_timing.rs](../../IDAX_sandbox/src/agentenv/fork_timing.rs) | `vendor/agentenv/src/sandbox/firecracker/` | 内部 `storage_mode` 配置校验、**默认进程内 Rust Broker（`spawn_blocking` + RAII `OwnedFd` + 轻量 `idax-broker.sock` 诊断监听 + 共享截止时间 VSOCK 重连，保留 `IDAX_BROKER_IMPL=python` 对照）**、`publish_bundle`/`validate_bundle`（同盘 hardlink）、`NATIVE_LEASES` 租约、**后台有界 `NativeBlockGC`（含 `stop` quiesce）** 与 `CLOCK_MONOTONIC` 时间线埋点 |
| [src/measure/agent_replay.py](../../IDAX_sandbox/src/measure/agent_replay.py) + [layout.c](../../IDAX_sandbox/src/measure/layout.c) | 注入 guest `/run/` 与内核布局校验 | 冻结轨迹回放器（支持 `IDAX_REPLAY_DRAIN_HEAD=1`）与 guest `kcore`/`kpageflags` 内核结构体偏移验证 |

### 3.2 构建输入与集成脚本
- [prepare.py](../../IDAX_sandbox/scripts/prepare.py) 按[来源锁](../../IDAX_sandbox/config/sources.lock.json)校验归档。A 使用 `vendor/agentenv-upstream/`。C 在独立的 `vendor/agentenv/` 中先应用一次 [AgentENV 存储补丁](../../idaxfs/dependencies/agentenv.patch)，再由 `scripts/apply-*.py` 集成驱动、服务与 VMM 改动。
- 脚本自动导出 `IDAX_sandbox/build/integrated/patches/` 供检查。无需手动应用生成的差异。当前实验安装见[评测构建](../../evaluation/setup/README.md)。
- [build_manifest.py](../../IDAX_sandbox/scripts/build_manifest.py) 分别生成 `build/upstream/build-manifest.json` 和 `build/integrated/build-manifest.json`。[configure.py](../../IDAX_sandbox/scripts/configure.py) 的 `--backend` 选项按清单生成独立的 `service.toml` 和环境文件。历史 `--mode` 入口保留 `overlaybd.toml` 和 `idax.toml`。
- [broker.py](../../IDAX_sandbox/scripts/broker.py) 保留 Python 版捕获事务控制器，[control.py](../../IDAX_sandbox/scripts/control.py) 提供 Unix `SCM_RIGHTS` 和 VSOCK 持久连接。
- [嵌套宿主](../../IDAX_sandbox/scripts/lab.py)运行 P0–P4 集成检查。[操作手册](../../IDAX_sandbox/docs/runbook.md)说明选择方法。论文矩阵只保留历史结果。
  - `tests/fork_compact.py` / `tests/p3_compact.py`：VSOCK 回复批写、批量准备重叠与 C1–C3（Compaction + `vmsplice` GUP pin 保守保留）正确性测试；
  - [重连与解冻测试](../../IDAX_sandbox/tests/test_reconnect.py)使用 Unix socket 检查重试、重验证顺序和描述符释放。

### 3.3 应用采样与回放

[workloads](../../evaluation/workloads/README.md) 统一任务、采样和冻结。[runner](../../evaluation/workloads/runner/README.md) 执行整图，[checkpoint](../../evaluation/checkpoint/README.md) 用同一个执行器测量保存和恢复片段。阶段计划、测试和验收见 [improvements](../../improvements/README.md)。

## 4. 核心数据结构速查

| 数据结构 | 所在文件 | 关键字段与不变量 |
| :--- | :--- | :--- |
| **`IDAXBLK1` 64-bit Radix Entry** | `shared_index.rs` / `native_block.inc` | `[63:62]` 类型（0 空/1 BODY/2 NODE/3 ZERO），`[61:54]` 8-bit 槽位（`0..255`），`[53:0]` 偏移（NODE 为 4 KiB 页号，BODY 为 512 B 扇区号） |
| **`struct idax_device`** | [idaxfs/linux/idax/view.h](../../idaxfs/linux/idax/view.h) | 管理控制区 `control`、aperture 基址/容量、`page_maps` XArray、`window_pool`（顶部 1 GiB `genalloc`）、DMA 请求槽位与统计计数 |
| **`struct idax_block_request`** | [idaxfs/linux/idax/uapi.h](../../idaxfs/linux/idax/uapi.h) | `IDAX_NATIVE_BLOCK_ROOT` 事务请求：携带 `generation`、`image_bytes`、`entry`、`level`、来源绑定数组与 `mutable_count` |
| **`struct Idax` / `struct State`** | [IDAX_sandbox/src/firecracker/idax.rs](../../IDAX_sandbox/src/firecracker/idax.rs) | Firecracker 设备与可序列化快照状态：保存 `control`/`aperture`/`capacity`/`irq`、`bindings[1024]`、`generations[1024]`、`windows`、`eager`、`hints`（上限 4,096）与 `quiesced` 捕获屏障标志 |
| **`struct DirtyMemoryRange`** | [IDAX_sandbox/src/firecracker/dirty_ranges.inc](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc) | 增量 RAM 导出单元：`base_host_virt_addr`、`image_offset`（仅累计 GuestMemory）、`length`、`zeroed`、`discarded` |
| **`NATIVE_LEASES`** | [IDAX_sandbox/src/agentenv/idax.rs](../../IDAX_sandbox/src/agentenv/idax.rs) | 进程级 `BTreeMap<String, Vec<File>>`，随 `RuntimeArtifactSet` 生命周期持有全部只读正文、radix 节点与旧 binding FD |

---

> **上一篇**：[代码实现部分导读](README.md) · **下一篇**：[02. 核心接口与协议手册](02-interfaces-and-protocols.md)
