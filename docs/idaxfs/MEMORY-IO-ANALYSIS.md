# 内存与 I/O

IDAX 的主要收益来自消除各 VM 对同一不可变文件的重复缓存，以及减少完整 VM 快照中的文件正文。每个 VM 仍保留普通 RAM、私有修改、页表、来源描述和控制状态。

## 总量与分解

| 组成 | IDAX | OverlayBD |
| --- | --- | --- |
| 不可变文件正文 | 宿主来源文件缓存，多 VM 按物理页共享 | 各 guest 普通文件缓存 |
| 私有修改、应用缓冲区与匿名内存 | 每 VM 独立 | 每 VM 独立 |
| guest 设备页描述和共享范围 | 随实际 mmap 范围建立；短期 read 可省去长期描述 | 普通 page cache 元数据 |
| 来源索引 | 共享只读节点＋各 VM 根与请求窗口 | 后端层索引及普通块路径状态 |
| 保留快照 | RAM/device 文件缓存、根盘及控制元数据 | 同类文件，RAM 中保留更多 guest 文件缓存 |
| 页表和控制器 | 每 VM PTE/EPT、来源 FD 与控制状态 | 每 VM PTE/EPT、后端与控制状态 |

总内存采用 **全部 VM、后端、控制器、来源和保留快照的驻留 PFN 并集**。同一物理页计一次。执行峰值来自 cgroup `memory.peak`，内存积分对任务执行区间的 `memory.current` 积分，单位为 GiB·s。二者与任务结束后的 PFN 观察对应不同时间范围。

文件数据缓存物理并集，将 guest 普通文件页映射到 host PFN，再与宿主来源正文缓存去重。目录页、块设备缓冲页和 RAM snapshot 分开列出。`Cached−Shmem` 保留为 guest 观察值。所有分项已包含在总内存中。

## 为什么设备地址覆盖不等于内存占用

binding 描述来源坐标，aperture 提供 guest 设备地址空间，设备页描述和正文驻留各有独立生命周期。虚拟范围很大时，也可以仅为实际访问范围分配描述和读取正文。

设备描述按 2 MiB 小节登记。本机 `struct page` 为 64 B，每小节约需 32 KiB 描述。紧凑窗口把分散来源放入相邻设备地址，降低为大量低密度小节重复分配描述的成本。分散七 VM 机制实验中，描述从合计 280 MiB 降到 3.5 MiB；短期 read 的长期设备页描述为 0。

## 来源预读与 I/O

共享路径通过宿主文件缓存取得正文，冷来源会触发实际存储 I/O。扩大来源预读与大页覆盖可以减少缺页和 EPT 建表次数，也会读取相邻文件或暂未访问的字节。当前密度提示阈值为 64 KiB，工具间回收合并所有活跃 VM 的保留范围，再释放其余可回收窗口。

IDAX 与 OverlayBD 的普通块路径都使用正文 Direct I/O，并执行 durable FLUSH/FUA。应用 `read` 返回字节、后端 `read_bytes`、guest 块 I/O、宿主来源缺页覆盖是不同观察量。mmap 的正文访问不产生对应 read syscall，需结合缺页及设备 I/O 理解。

## 最新应用结果

18 个场景的总内存下降 **11.0%–42.9%**，普通文件缓存物理并集下降 **51.1%–79.7%**。以下为七条轨迹的代表场景，数值是每侧两次测量的中位数。

| 任务与策略 | IDAX 总内存 MiB | OverlayBD 总内存 MiB | IDAX / OverlayBD 执行峰值 MiB |
| --- | ---: | ---: | ---: |
| Prettier GRPO | 3307.2 | 3783.1 | 3817.1 / 4165.8 |
| Sphinx BPO | 3109.7 | 4257.6 | 3221.4 / 4316.2 |
| Xarray TVCache | 4970.2 | 8699.5 | 5129.2 / 8901.2 |

Xarray 的共读依赖与文件工作集更大，文件共享对总量的贡献更高。Prettier 的应用私有内存占比更高，因此文件缓存降低后，总内存下降幅度较小。完整分解见[page-cache.csv](../../idaxfs/performance/data/README.md)、[memory.csv](../../idaxfs/performance/data/README.md)及[总体结果](../../idaxfs/performance/RESULTS.md)。

## 测量方法

正常时延、CPU 和内存使用 72 个未跟踪样本。36 个独立详细回放使用 strace 跟踪原工具命令的完整进程树，累计普通文件成功 read/write 字节与调用耗时；已删除但仍打开的临时文件也参与统计。管道、socket、设备和 proc/sys 单列为排除项，失败调用单独计数。

全部压缩 trace 共 6,471,911 次调用，汇总时逐条重新核对分类。36 次详细回放中的普通文件 fsync/fdatasync 调用数为 0，对应同步耗时记为“不适用”；checkpoint 的持久同步计入保存时间。详细回放的采集开销单独报告。

guest 先读取页标志及 inode 类型，再经 QEMU 的 GPA→HVA 和 host pagemap 得到 PFN。页结构偏移用同一内核配置编译验证。源页身份采样要求页表项在观察时有效；定向共享实验在既定等待结束后同步触达，再采集共同 PFN。

源码：[memory.py](../../idaxfs/performance/scripts/memory.py)、[agent_cache_observer.py](../../idaxfs/performance/scripts/agent_cache_observer.py)、[agent_cache.py](../../idaxfs/benchmarks/support/agent_cache.py)、[agent_io_reconcile.py](../../idaxfs/performance/scripts/agent_io_reconcile.py)。
