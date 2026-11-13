# 内存与 IO 成本分解

以下编号第 1–8 节保留 2026-11-12 的历史池路径分析。当时实现采用 11 月 11 日优化后的默认 eager 设备描述与 4 MiB ublk 缓冲。实现机制见[架构](ARCHITECTURE.md)，历史阶段见[合并结果](../improvement/history/RESULTS.md)。

主要成本为：**每 VM 固定 64 MiB 的设备页描述、活动池与持久 upper 的双份正文、自有私有页状态、重复持久化记录，以及大写集 checkpoint 的第二套索引构造。** 现有只读共享已经节省正文，但这些成本使小源码负载的总内存仍高于 OverlayBD。

## Native P3/P4 当前成本

native 已退出 active pool、自有私有页状态、重复恢复提交与持久 radix 构造。原位 seal 保留正文 inode/offset，index 由内存中的 native 映射构造；来源绑定按 inode 合并物理区间，设备描述随实际引用退出。机制见 [NATIVE-CHECKPOINT](NATIVE-CHECKPOINT.md)。

四 VM 冷缓存实验中，checkpoint 后正文物理并集为 272 MiB；唯一必要版本为 `252 + 4×4 = 268 MiB`，另有仍在来源映射中的旧 base 前 4 MiB。扩大 PFN 并集的配对中位比为 0.6132，减少 38.7%。设备描述约 4.09 MiB/VM；固定开销的比较使用后端加控制器 PSS。

大写集承担普通 folio 转不可变来源的交接成本。交付 basic #168 下，256 MiB 已有 mmap 覆盖的单对诊断中，native 暂停 441.886 ms，对照 231.168 ms；freeze 275.708 ms、后端 seal/index/发布 1.566 ms、来源绑定 28.385 ms、guest install 129.423 ms。install 内来源登记 32.928 ms、PTE 撤销 16.608 ms、逐页失效 42.643 ms；交接后的完整映射重访另需 206.804 ms。主要优化对象是写回/冻结、来源控制、批量缓存/PTE 交接与重访。

Prettier 与 16 代生命周期包含双方相同的 free-page reporting。2 MiB 报告粒度留下的小块空闲 RAM 会造成 QEMU 匿名驻留波动；4 KiB 粒度的配对验证与完整组件分解见[当前阶段结果](../improvement/20261112-overlaybd-native/RESULTS.md#14-p3p4-实现与实验配置)。

## 1 数据和口径

| 数据 | 配置 | 说明 |
| --- | --- | --- |
| [阶段采样](../improvement/history/data/memory/stages/observations.csv) | Prettier，1/4 VM，各版本单轮 | 观察各项优化的内存组成 |
| [应用逐轮数据](../improvement/history/data/memory/main-cold-final/observations.csv) | Prettier、Sphinx 的 1/4 VM，Xarray 的 1 VM；每条件每版本五轮 | 启动、热工具和 checkpoint |
| [IO 样本](../improvement/history/data/memory/io-final-targeted.json) | 256 MiB 文件，当前 IDAX 与 OverlayBD 各一轮 | 七项 IO、同步分项、checkpoint 和内存生命周期 |
| [当前性能结果](../performance/RESULTS.md) | 共享、首次私有化及应用实验 | 不同阶段的关键结论和数据入口 |

主配置为每 VM 4 vCPU、3 GiB 普通 RAM、1 GiB ext4 数据盘。IDAX 默认设备窗口为 4 GiB，每代池逻辑长度为 1 GiB。两边关闭 KSM，QEMU 使用 `cache=none`；宿主 upper 仍经 buffered pwrite 进入文件缓存。

总量采用 `expanded_physical_union_bytes`：相关 QEMU、后端、控制器及辅助进程的宿主 PFN，与实验 backing 文件驻留 PFN 求并集后乘 4096。共享映射只计一次。PSS 定位各进程，guest Cached、Slab、PageTables 和设备描述解释 QEMU 内部组成。宿主内核的 KVM 页表及 ublk 等按部署开销另列。MiB 为 2²⁰ 字节。

## 2 多 VM 的共享与私有化

多个 QEMU 映射同一只读层 inode 的同一偏移，经 KVM 和 guest DAX 引用同一宿主物理页。共享键是来源对象、偏移和版本。复制成另一个 inode 会形成另一组文件缓存。

每 VM、每 epoch 的首次写进入独立 tmpfs 池。部分写保留旧字节，整页覆盖直接填入新内容。其他 VM 和历史快照继续引用原来源。

四个 VM 完整读取同一 64 MiB 文件后，文件映射 PFN 并集为 64 MiB；每个 VM 修改相同位置的 4 MiB 后为 `60 + 4 × 4 = 76 MiB`。同轮 OverlayBD 的 guest 文件映射为 `256 → 256 MiB`，宿主层文件缓存另占空间。

最新 Prettier 四 VM 样本中，71.25 MiB backing 页被至少两个 QEMU 共享，跨映射重复计数为 213.70 MiB。四 VM 的设备页描述同时占 256 MiB。共享产生的收益被固定描述及其他状态抵消。

checkpoint 封存池 P，父实例和内存快照消费者继续引用 P，新写进入 Q。从持久层恢复的消费者引用磁盘层 inode；P 与持久层属于两个 backing 对象。

## 3 活动池和 upper 重复驻留

```text
应用写入 → active pool 页 A → guest 写回快照 → virtio/ublk
                                              → upper 文件缓存页 B → 存储
后续读取 → 页 A
```

fsync 完成持久化后，A 和干净的 B 都可继续驻留。稳定槽复写限制 upper 内的历史追加，正文仍同时位于池与 upper 两处。

| 256 MiB IO 样本的对象 | 保存前驻留 |
| --- | ---: |
| active pool | 265.164 MiB |
| active upper.data | 265.168 MiB |
| 合计 | 530.332 MiB |
| 测试文件正文 | 两处各约 256 MiB |

保存完成后，当前实现对 sealed payload 执行定向缓存释放：建议释放 265.195 MiB，耗时 12.22 ms，sealed 文件剩余 48 KiB，封存池继续驻留 265.195 MiB。组物理并集由 1024.758 降至 791.594 MiB，净减少 233.164 MiB；保存过程增加的后端状态和其他对象解释其余差额。

active 代继续承担两份正文。guest 释放 folio 引用后，tmpfs backing 的实际驻留仍由文件和映射生命周期决定。改用普通 guest 私有缓存后，活动阶段也存在 guest 缓存与宿主 upper 缓存；新的共享收益应在封层交接后通过释放 guest 正文实现。

## 4 内存分解

### 总量与组件

Prettier 第二次 durable 后，单位 MiB：

| 条件 | 优化前 | 当前默认 | OverlayBD | 当前较对照 |
| --- | ---: | ---: | ---: | ---: |
| 1 VM 物理并集 | 1148.38 | 538.37 | 504.67 | +33.70，+6.7% |
| 4 VM 物理并集 | 3984.83 | 1838.56 | 1704.56 | +134.00，+7.9% |

| 组件 | 1 VM 当前/对照 | 4 VM 当前/对照 |
| --- | ---: | ---: |
| 控制器 PSS | 10.92 / 10.75 | 12.08 / 11.56 |
| QEMU PSS 合计 | 503.35 / 400.39 | 1780.66 / 1576.47 |
| 后端 PSS 合计 | 10.49 / 11.83 | 27.85 / 29.02 |
| 进程外 backing 唯一页 | 2.23 / 70.28 | 3.29 / 72.80 |

控制器与后端在小源码负载中已接近 baseline。主要差额集中在 QEMU 内的设备描述、guest 状态和正文。

前两项优化——ublk 注册缓冲从 128 降到 4 MiB、约 60 MB 完整 manifest 改为约 1 KiB 紧凑表示——已使 1/4 VM 总量降至 536.05/1844.04 MiB，接近最终值。receipt 身份共享进一步减少字符串和序列化副本。

READY 时原采样范围的四 VM 总量差额为 268.46 MiB，共同读取后降为 143.77 MiB，第二次 durable 后为 133.38 MiB。该范围由 QEMU、后端和 backing 组成；上表采用包含控制器与辅助进程的扩大范围。

### 设备描述与写集状态

默认 4 GiB aperture 的每个 4 KiB 页登记一个 64 B `struct page`：

```text
4 GiB / 4 KiB × 64 B = 64 MiB/VM
```

可选 sparse 模式按 2 MiB subsection 登记只读来源；可写池仍整池登记，每个新地址的 1 GiB 池产生 16 MiB 描述。两次 checkpoint 后描述为 49.16 MiB/VM。相应 1/4 VM 总量是 518.33/1739.37 MiB；单 VM 两次暂停为 13.38/9.54 ms，默认模式为 9.11/5.22 ms。

| 256 MiB 文件的 guest 对象 | 成本 |
| --- | ---: |
| 首次填充后 65,623 个 private descriptor，128 B/页 | 8.011 MiB |
| 热读后 file/state chunk、登记等 | 2.065 MiB |
| 七项 IO 后 67,882 个 private descriptor | 8.286 MiB |
| 默认设备描述 | 64 MiB |

对象计数按结构大小计算；分配器取整、XArray 节点和 slab 页另由 guest slab 描述。private descriptor 随本代触碰页数增长；文件状态还随文件别名增长。

256 MiB 压力场景中，后端 PSS 比 OverlayBD 多 9.583 MiB，checkpoint 后多 27.460 MiB，主要对象为 receipt 树、布局 chunk、candidate owners/changes、索引节点和临时向量。

同一压力序列的总量反而已有优势：checkpoint 前为 1024.758/1946.621 MiB，之后为 791.594/1947.133 MiB。OverlayBD 的追加 upper 缓存达到约 1326.81 MiB；IDAX 稳定槽限制了反复覆盖的历史正文增长。小源码场景需要削减固定成本，覆盖场景需要保留已有写入和空间收益。

### 共享收益的规模

N 个 VM 全部读取 S 字节的同一文件时，IDAX 正文可接近 S，OverlayBD 的 guest 正文为 N×S，另有宿主文件缓存。N=4、S=64 MiB 时，共享可省约 192～256 MiB；当前四 VM 的设备描述恰为 256 MiB。

因此需要同时观察两项：正文是否按共享版本去重，以及总物理并集是否低于 OverlayBD。总量还包含在途缓冲、guest/host 元数据与普通运行内存。释放 guest 私有页后，普通 RAM 的宿主驻留也要在实验中确认。

## 5 读写分解

256 MiB 文件完成填充和 fsync 后，按下表执行。写吞吐包含周期同步及最终 fsync。

| 操作 | 并发/同步间隔 | IDAX MiB/s | OverlayBD MiB/s | 相对变化 |
| --- | --- | ---: | ---: | ---: |
| 4 KiB 顺序读 | 1 线程，10,000 次 | 4013.8 | 7171.1 | −44.0% |
| 4 KiB 随机读 | 4 线程，各 10,000 次 | 14431.3 | 15458.2 | −6.6% |
| 4 KiB 随机覆盖 | 1 线程，每 16 次 fsync | 36.56 | 72.84 | −49.8% |
| 64 KiB 顺序覆盖 | 4 线程，每 64 次 fsync | 1683.9 | 756.2 | +122.7% |
| 256 KiB 随机覆盖 | 4 线程，每 16 次 fsync | 1725.5 | 783.0 | +120.4% |
| 1 MiB 顺序覆盖 | 1 线程，每 8 次 fsync | 1673.7 | 742.6 | +125.4% |
| 4 MiB 顺序覆盖 | 1 线程，每 2 次 fsync | 1636.7 | 730.4 | +124.1% |

首次创建并填充文件耗时 419.70/321.03 ms，当前实现增加 98.67 ms。首次分配、私有化和布局建立与稳定覆盖分别计量。

### 私有热读

10,000 次 4 KiB 顺序读耗时 9.732/5.447 ms，guest CPU 为 9.488/5.021 ms。后端请求增量为零；每次调用增加约 0.428 μs，pread P50 为 924/498 ns。

当前私有命中仍经过 inode/DAX 保护、cache gate、file chunk、page state、range lock 和 nofault 复制。普通 page cache 接管私有页的目标是合并这一层自有查找与保护。共享读取没有私有 range lock，需要独立观察其来源解析和复制成本。

Prettier 五轮中位数：1/4 VM 的热工具时间分别增加 5.1%/6.6%。四 VM 每 worker 热工具多 10.25 ms，其中两次 rg 多 8.12 ms；共享文件的搜索 CPU 是应用侧主要差额。

### 首次转换和并发写

首次私有化处理页初始化、文件索引切换和已存在 PTE。预备页消除了分配和旧正文复制后，PTE/rmap/TLB 仍构成成本。11 月 9 日 256 MiB 准备场景首次 4 KiB 写为 177.09/125.91 ms，重复写为 123.37/118.02 ms；预先清除 PTE 后首次写降至 131.43 ms。这说明优化映射维护能解释主要首次写差额。

大块覆盖已受益于批量复制、稳定槽和成批同步。当前四线程 64/256 KiB 写的宿主锁等待为 34.05/50.32 ms；频繁 fsync 场景仅为 0.938 ms。两者对应不同瓶颈。

## 6 fsync 分解

10,000 次 4 KiB 随机覆盖，每 16 次 fsync，含最终同步共 626 次：

| 分项 | IDAX | OverlayBD |
| --- | ---: | ---: |
| 应用墙钟 | 1068.384 ms | 536.272 ms |
| fsync 累计 | 1055.777 ms | 525.040 ms |
| 平均 fsync | 1.687 ms | 0.839 ms |
| 墙钟减 fsync | 12.607 ms | 11.232 ms |
| guest CPU | 115.146 ms | 25.528 ms |
| 后端 CPU | 300 ms | 180 ms |

总差额 532.112 ms 中，fsync 增加 530.737 ms，占 99.7%。普通 pwrite P50 为 1096/974 ns，写 syscall 本身接近。

| 当前后端内部阶段 | 累计 |
| --- | ---: |
| 请求 / FLUSH 数 | 12,500 / 1250 |
| 队列饱和 | 0 |
| 锁等待 | 0.938 ms |
| WRITE | 61.832 ms |
| FLUSH | 547.108 ms |
| FLUSH 内 storage_sync | 280.394 ms |
| FLUSH 内 metadata_sync | 266.176 ms |

后两项包含于 FLUSH，FLUSH 又包含于应用同步等待。扩大缓冲无法解决该链路：历史十轮中 128/4 MiB 缓冲的同步写时间为 1089.47/1095.20 ms。

虽然正文覆盖稳定槽，ext4 日志及元数据仍新增 1875 个设备页，触发相同数量的 layout mapping change。后端写入比应用多 7,680,000 B，块接口字节放大为 18.75%。整个 upper 的 `layout_dirty` 使 1250 次同步全部走 data/index 分支。

每次 FLUSH 在原生数据/索引同步后继续提交 IDAX 恢复记录，包含额外文件同步与目录同步。final fence 已放在 journal commit 之后，`durable_through()` 已复用完成进度；重复恢复职责仍存在。下一版应保留原生 journal、FLUSH/FUA 顺序，由 OverlayBD writable/sealed index 承担恢复，将层配置发布放在 checkpoint。

源码：[guest 同步](../linux/idax/upper.c)、[块层 PREFLUSH/FUA](../linux/idax/idax.c)、[宿主 flush](../src/overlay_upper.rs)、[恢复记录发布](../src/durable.rs)。

## 7 checkpoint 分解

小源码写集已经取得低暂停。五轮中位数，单位 ms，四 VM 按 worker 平均：

| 条件 | 暂停 IDAX/对照 | 请求至 durable IDAX/对照 |
| --- | ---: | ---: |
| Prettier 1 VM | 9.48 / 44.19 | 20.90 / 43.88 |
| Prettier 4 VM | 12.84 / 43.00 | 24.25 / 42.58 |
| Sphinx 1 VM | 6.65 / 50.45 | 16.53 / 50.16 |
| Sphinx 4 VM | 9.79 / 42.82 | 20.94 / 42.40 |
| Xarray 1 VM | 6.26 / 42.99 | 16.45 / 42.70 |

256 MiB IO 序列后的 checkpoint 为另一种成本结构：

| 当前阶段 | 时间 |
| --- | ---: |
| prepare 往返 | 27.649 ms |
| frame / detach | 10.059 ms |
| 池 seal | 6.037 ms |
| 内存根发布 | 12.318 ms |
| 新池绑定 | 3.261 ms |
| install / resume | 0.663 ms |
| guest 暂停 | 59.793 ms |
| 恢复后等 durable | 104.438 ms |
| 请求至 durable | 164.427 ms |

OverlayBD 暂停为 20.912 ms，请求至 durable 为 20.546 ms，分别采用应用暂停与请求完成计时边界。

后台只复制 40 KiB，复用约 265.156 MiB 正文，却准备了 67,890 页和 2201 个索引节点。candidate prepare 为 79.229 ms，其中 apply 62.650 ms；索引追加 401,993 B 仅用 1.324 ms，同步 0.227 ms。主要耗时在页映射构造与树更新。

`Prepared::advance()` 将 chunk/runs 展开成逐页 owners/changes，再交给 `apply_pages()`；叶节点又逐页扫描、构造范围和合并。替换第二套索引职责比继续微调树操作更直接。

恢复后首遍 pread 为 0.234 ms，第二遍 0.012 ms；立即 fsync 为 104.42 ms，对照 0.032 ms。新代同步等待前代 durable，使后台保存影响恢复后的应用。验收需要同时覆盖暂停、durable、首遍访问和首次同步。

## 8 历史结论与下一版方向

| 历史机制 | 已解决的成本 | 继续存在的成本 |
| --- | --- | --- |
| A11/A14 私有 RAM 页与原位封层 | 统一文件内容，宿主封层复用正文 | 自有私有页状态、映射交接、恢复记录 |
| P16 运行期准备 | 缩短冻结阶段工作 | checkpoint 后重新 fault；256 MiB 暂停加首遍为 157.26/21.38 ms |
| P17～P20 同页池与映射保留 | 保留页身份，减少首遍映射重建 | 池/upper 正文重复、来源生命周期、保存依赖 |
| 三轮局部优化 | 减少缓冲、完整视图展开和无 VMA 写维护 | 固定设备描述、私有状态和第二套持久链 |

下一版基于 OverlayBD 私有写层和原位 seal：普通 page cache 持有私有页，ext4 负责原生写回，OverlayBD index 负责持久恢复。checkpoint 后通过文件缓存索引和已有 VMA 把驻留私有页转换到 sealed 来源，复用 inode/offset，释放 guest 正文；只读设备描述按实际来源范围建立。

这一方向需要明确完成缓存混合访问、私有转共享的批量映射交接、原生 seal 的持久发布，以及释放 guest 正文后的宿主 RAM 回收。各阶段先通过语义与性能验收，再进入下一阶段。详细设计、代码边界和关键实验见 [新路线目录](../improvement/20261112-overlaybd-native/README.md)。
