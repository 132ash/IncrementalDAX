# 系统架构（Architecture）

本章从系统边界与数据/控制流的角度，说明 IDAX 的六层组件如何协作，以及一次文件访问如何通过三级地址映射最终落到宿主机的只读物理页上。

## 1. 设计分层与组件职责

IDAX 采用“**guest 内核负责缓存与访问判定、QEMU/KVM 负责安全映射与缺页注入、每沙箱独立存储服务负责封层与索引、Python 控制器负责编排与回收**”的分层架构。

```
+-------------------------------------------------------------------+
|                        Python 控制面控制器                         |
|   (沙箱编排、Checkpoint 调度、分支恢复、有界 BlockGC 版本回收)        |
+---------------------------+---------------------------------------+
                            | 控制协议 (block-root / snapshot / GC)
      +---------------------+---------------------+
      v                                           v
+-----------------------------------+   +---------------------------+
|         L2 Guest VM (沙箱)        |   |   IDAX Native 存储服务     |
| +-------------------------------+ |   |  (每沙箱独立进程, Rust)    |
| | 应用程序 (read / mmap / write) | |   | - OverlayBD 私有写层      |
| +---------------+---------------+ |   | - ublk 设备后端 (O_DIRECT)|
| | ext4 文件系统  | IDAX Guest 驱动| |   | - FLUSH/FUA 独占屏障      |
| | (路径/inode/  | (索引查询/共享 | |   | - 原位封层与只读来源发布   |
| |  块布局/日志) |  范围/页交接)  | |   | - 4 KiB radix 共享索引    |
| +-------+-------+-------+-------+ |   +-------------+-------------+
|         |               |         |                 ^
|   普通块路径        DAX 设备窗口    |                 | virtio-blk -> ublk
+---------+---------------+---------+                 |
          |               |                           |
          v               v                           |
+-------------------------------------------------------------------+
|                    QEMU (IDAX 设备) + KVM 扩展                     |
| - 管理只读来源 FD、设备地址窗口 (aperture) 与 binding/generation    |
| - 处理来源缺页、建立只读 EPT 映射、执行预读与有界恢复预映射 (<=2MiB)  |
+-------------------------------------------------------------------+
|                     宿主文件系统与共享物理页缓存                     |
|             (基础镜像 + 各代原位封存的不可变只读来源文件)             |
+-------------------------------------------------------------------+
```

各组件的清晰职责如下：

| 层级 | 组件 | 核心职责 |
| :--- | :--- | :--- |
| **文件系统层** | Guest `ext4` | 目录树、路径解析、inode 生命周期、逻辑块分配、权限与日志恢复 |
| **客户机缓存层** | Linux 普通页缓存 + IDAX Guest 驱动 | 普通 folio 维护、按需查询块索引、共享范围安装、写时私有化、驻留页交接与空闲页报告 |
| **设备模拟层** | IDAX QEMU 设备 | 只读来源 FD、设备窗口与 binding/generation 管理，来源预读、窗口预填和策略切换 |
| **虚拟化内存层** | Host KVM 扩展 | 来源区域缺页、只读 EPT、已有邻页预映射与大页映射策略 |
| **数据存储层** | IDAX Native 存储服务（Rust） | 每沙箱私有写层、FLUSH/FUA 屏障、原位封层与共享 radix 索引发布 |
| **编排控制层** | Python 控制器 | 沙箱调度、交接期策略、保存与恢复、来源退休和 BlockGC |

> **命名说明**：仓库中 Rust crate 与 QEMU 设备名称仍沿用 `incremental-dax`，文档中统一简称为 **IDAX**。

## 2. 核心抽象：三级地址映射

理解 IDAX 的关键，是理清“一个应用看到的文件偏移，如何一步步落到宿主机的只读物理页”。IDAX 将这个过程拆解为三层解耦的映射关系：

### 第一级：`（inode 代次, 文件偏移） → 逻辑磁盘块`
- **维护者**：Guest `ext4`。
- **特点**：完全沿用成熟的文件系统语义。当文件被截短（truncate）或删除重建时，inode 代次（generation）变化，IDAX 缓存的映射会自动失效并重新解析，天然避免旧数据串读。

### 第二级：`逻辑磁盘块 → （来源槽位, 封存文件偏移）`
- **维护者**：共享只读块索引（4 KiB 节点的 radix 树，单节点扇出 512）。
- **特点**：这是一张随 checkpoint 增量演进的不可变版本树。沙箱启动时只拿到当前版本的**根描述**与**来源表**，访问文件时才在索引树中按逻辑块号查出该块位于哪一个只读来源文件的哪一个偏移。

### 第三级：`（binding, generation, 设备偏移） → 宿主只读来源 FD 与物理页`
- **维护者**：IDAX Guest 驱动、QEMU 设备与 KVM 扩展协同维护。
- **特点**：`binding` 标识一个只读来源坐标，`generation` 防止版本复用导致的过期映射，`aperture` 提供 guest 可见的设备物理地址窗口。当 guest 访问映射到该窗口的只读页时，KVM 将其 EPT 项直接指向宿主机上对应的只读文件页，从而实现多个 VM 共享同一宿主 PFN。

这三级解耦带来了一个直接好处：**文件语义变化只影响第一级，版本快照演进只影响第二级，内存地址空间管理只影响第三级**，每一层都可以独立演进与验证。

## 3. 两种访问路径的协同

在运行期间，IDAX 同时存在两条数据路径，它们在同一个 inode 的页缓存中无缝共存：

1. **共享只读路径（IDAX 路径）**：用于读取基础镜像或已封存 checkpoint 中的未修改块。数据无需经过 `virtio-blk` / `ublk` 拷贝进 guest 私有 RAM，而是通过短期 read 窗口或紧凑 mmap 窗口直接访问宿主机共享只读页。
2. **私有读写路径（标准块路径）**：用于承接新写入、被修改的共享页以及小于 4 KiB 或不满足共享条件的边界文件。数据先写入普通 4 KiB folio，再经由 `ext4 → virtio-blk → ublk → IDAX native 存储服务` 落盘到当前沙箱私有的 OverlayBD upper 层（正文开启 `O_DIRECT`）。

控制器按生命周期安排映射准备：正常运行由 QEMU 同步预填新紧凑窗口；checkpoint 交接期间并行预读来源，暂缓父 VM 的整段来源与窗口 EPT 预填；子分支恢复则完成记录热范围的准备。`x-idax-window-policy` 返回切换前的策略，控制器在交接成功或异常退出时恢复该值。当前开关和阶段时序见[原生 Checkpoint](NATIVE-CHECKPOINT.md)。

## 4. 实验与运行环境拓扑

IDAX 的完整实验环境采用**两层嵌套虚拟化**架构，以确保物理内存统计与资源隔离的可复现性：

- **物理机（L0）**：运行宿主内核与监控环境（如 Xeon 8562Y+ 24 物理核固定 2.8 GHz）。
- **L1 宿主 VM**：作为受控实验宿主（例如 24 vCPU / 24 GiB），运行修改后的宿主机 KVM 扩展、QEMU、ublk 后端、Python 控制器与 cgroup v2 统计。
- **L2 沙箱 VM**：每个被测 Agent 沙箱作为一个独立的 L2 VM 运行（例如 2 vCPU / 3 GiB），运行带 IDAX 驱动的 guest 内核。

## 5. 源码模块导航

为了方便对照架构阅读源码，以下列出各层的核心实现文件：

| 层次 | 关键源码文件 | 职责说明 |
| :--- | :--- | :--- |
| **Guest 内核驱动** | `native_cache.c`、`native_block.inc`、`native_ranges.inc` | 混合页缓存管理、块索引查询、共享范围安装与写时拆分 |
| **Guest 窗口与目录** | `native_catalog.inc`、`native_window.inc`、`native_short_read.inc` | 根描述与来源绑定管理、紧凑 mmap 窗口、小文件短期 read 窗口 |
| **Guest 页交接与回收** | [page_map.c](../../idaxfs/linux/idax/page_map.c)、[native_reclaim.inc](../../idaxfs/linux/idax/native_reclaim.inc) | 64 页批次交接、写保护与回收 |
| **QEMU 窗口与恢复** | [idax.c](../../idaxfs/linux/qemu/idax.c)、[native_window.inc](../../idaxfs/linux/qemu/native_window.inc)、[native_hints.inc](../../idaxfs/linux/qemu/native_hints.inc) | 来源 FD、窗口映射与策略、恢复提示 |
| **Host KVM** | [kvm-source-mapping.patch](../../idaxfs/linux/host-kvm/kvm-source-mapping.patch)、[idax_hints.h](../../idaxfs/linux/host-kvm/idax_hints.h) | 来源登记、提示保留、缺页邻页映射 |
| **Rust 存储服务** | [native.rs](../../idaxfs/src/bin/support/native.rs)、[native_sources.rs](../../idaxfs/src/bin/support/native_sources.rs)、[index_store.rs](../../idaxfs/src/index_store.rs) | 私有写层、只读来源、原位封层与 radix 索引 |
| **Python 控制器** | [native_catalog.py](../../idaxfs/linux/qemu/native_catalog.py)、[native_block_gc.py](../../idaxfs/linux/qemu/native_block_gc.py)、[native_memory.py](../../idaxfs/linux/qemu/native_memory.py) | 当前集合交接、策略生命周期、BlockGC 与 VM 状态保存恢复 |
