# 总体架构

IDAX 把文件系统中的不可变内容映射到宿主共享文件缓存。ext4 负责文件语义，OverlayBD 负责持久块存储，IDAX 负责来源定位、跨 VM 共享及保存恢复协调。实验运行在普通存储与 DRAM 上；来源尚未驻留时，需要从存储读取。

## 组件与边界

| 组件 | 运行位置 | 职责 |
| --- | --- | --- |
| ext4 | 沙箱 guest | 路径、权限、inode、文件布局、日志和 fsync |
| Linux 普通文件缓存 | guest | 私有页、脏页、写回与回收 |
| IDAX guest 驱动 | guest | 查询共享块索引、安装共享范围、写入转换、驻留页交接 |
| IDAX QEMU 设备 | 沙箱 host | 只读来源 FD、设备地址窗口、绑定代次和设备状态迁移 |
| KVM 来源映射扩展 | 沙箱 host | 来源缺页、EPT 映射、预读提示及恢复提示 |
| IDAX native 存储服务 | host，每沙箱一个 | OverlayBD 写层、FLUSH/FUA、原位封层、共享块索引发布 |
| Python 控制器 | host | 启动、冻结、来源关联、快照保存、子沙箱恢复和有界回收 |

性能实验的物理机运行一个独立 L1 宿主 VM，被测沙箱是 L2 VM。表中的 host 指 L1。每个样本使用相同的 L1 内核和 CPU 配额；IDAX 与 OverlayBD 的差别位于 L2 文件访问与配套后端路径。

## 数据流

```mermaid
flowchart TB
    App[应用 read / mmap / write] --> Ext4[ext4：文件语义和布局]
    Ext4 --> Cache[同一 inode 的缓存索引]
    Cache -->|未修改的封存范围| Lookup[文件偏移 → 磁盘块 → 共享只读块索引]
    Lookup --> Source[来源文件 + 偏移]
    Source --> Window[IDAX 设备窗口 / KVM EPT]
    Window --> Body[宿主共享文件缓存]
    Cache -->|普通页与私有修改| Folio[guest 普通 folio]
    Folio --> Writeback[ext4 写回 → virtio-blk → ublk]
    Writeback --> Upper[当前沙箱独立 upper]
    Upper -->|checkpoint 原位封层| Sealed[封存正文与新的索引根]
    Sealed --> Lookup
    Sealed --> Body
```

一个文件偏移已有普通 folio 时，以该页为准。其余合格的不可变范围可共享。`read/pread` 将来源内容复制到应用缓冲区；`mmap` 让应用页表直接映射来源。解释器堆、栈、应用缓冲区和私有修改仍属于各个 VM。

父沙箱新建文件后保存切点，封存层保留正文的 inode 和偏移。父沙箱及 child 随后访问这些字节时可以共享。某个 child 首次写入一页，只将该页转为自己的普通 folio；其他沙箱继续读取切点版本。

## 三种地址关系

| 坐标 | 维护者 | 含义 |
| --- | --- | --- |
| inode 代次、文件偏移 → 逻辑磁盘块 | ext4 | 文件当前布局，截短或重建后重新解析 |
| 逻辑块 → 来源槽、封存文件偏移 | 共享只读 radix 索引 | 当前磁盘版本的持久正文位置 |
| binding、generation、设备偏移 → 来源 FD/偏移 | IDAX guest、QEMU、KVM | VM 内实际访问位置及其有效代次 |

共享索引由 4 KiB 只读节点组成，扇出为 512。各 VM 共享索引文件及正文，只保存自己的根描述、修改覆盖、最近访问窗口和页表。稀疏小范围映射使用紧凑设备地址，连续范围保留线性映射。详细结构见[共享块索引](SOURCE-CATALOG.md)。

## 生命周期

1. **准备输入。** 固定任务镜像、ext4 布局和封存基础层，生成基础块索引。
2. **启动。** 创建独立 upper，关联索引根与只读来源表。文件记录按访问产生。
3. **执行。** read/fault 按请求范围解析来源，私有写入走普通 ext4 路径。
4. **普通 checkpoint。** 冻结并写回、原位封层、持久发布新根、更新 guest 读取状态，再解冻；父 VM 保留普通热页。
5. **分支保存。** 在冻结区间内交接合格驻留页，保存 RAM、CPU/设备、根盘与控制元数据。
6. **恢复与继续。** child 绑定切点来源、加载 VM 状态、准备热映射并 thaw，各自继续写入独立 upper。
7. **回收。** 释放退出的映射与设备描述；根据活跃根、guest 读取根及保留切点回收本会话拥有的索引和正文文件。

## 源码导航

| 入口 | 内容 |
| --- | --- |
| [native_cache.c](../../idaxfs/linux/idax/native_cache.c)、[native_block.inc](../../idaxfs/linux/idax/native_block.inc) | guest 文件缓存与按需块索引查询 |
| [native_ranges.inc](../../idaxfs/linux/idax/native_ranges.inc)、[native_catalog.inc](../../idaxfs/linux/idax/native_catalog.inc) | 变化、活跃与驻留集合，批量范围接口 |
| [native_window.inc](../../idaxfs/linux/idax/native_window.inc)、[native_short_read.inc](../../idaxfs/linux/idax/native_short_read.inc) | 紧凑 mmap 地址与短期 read 窗口 |
| [page_map.c](../../idaxfs/linux/idax/page_map.c)、[idax_hints.h](../../idaxfs/linux/host-kvm/idax_hints.h) | 设备页描述、KVM 提示管理 |
| [idax.c](../../idaxfs/linux/qemu/idax.c)、[native_hints.inc](../../idaxfs/linux/qemu/native_hints.inc) | QEMU 设备与提示恢复 |
| [native_block.py](../../idaxfs/linux/qemu/native_block.py)、[native_block_gc.py](../../idaxfs/linux/qemu/native_block_gc.py) | 根关联、读取根复用、版本回收 |
| [native_memory.py](../../idaxfs/linux/qemu/native_memory.py)、[rl_rollout.py](../../idaxfs/performance/scripts/rl_rollout.py) | 完整 VM 保存恢复和任务调度 |
| [native.rs](../../idaxfs/src/bin/support/native.rs)、[native_sources.rs](../../idaxfs/src/bin/support/native_sources.rs) | 存储控制、来源 FD 和同步屏障 |
| [native_snapshot.rs](../../idaxfs/dependencies/agentenv.patch)、[shared_index.rs](../../idaxfs/dependencies/agentenv.patch) | 原位封层、索引路径复制及持久发布 |
