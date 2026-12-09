# 03. 四大主要核心机制详解（论文 §3 System Design 主体）

> **本章定位**：严格聚焦**主要核心机制（Primary Mechanisms）**——即去掉任何一项都会导致“增量共享无法成立、内存省不下来、出现静默数据损坏、或长链必然空间爆炸”的本质设计。工程类时延优化（如 EPT 预填预算、Rust Broker、VSOCK 批处理）全部解耦至 [第 04 章](./04-secondary-optimizations-and-tradeoffs.md)。
>
> 四大核心机制与全栈三个本质难题一一对应：
> - **机制 1 + 机制 3** → 回答**问题一**：如何实现“私有可写层 → 共享只读层”的快速、无内存 Overhead 转换？
> - **机制 2** → 回答**问题二**：如何在“共享只读层 ↔ 私有可写层”并存与切换下保证读写性能与低元数据开销？
> - **机制 4** → 回答**问题三**：如何做多代数据整合与 GC，避免膨胀且不破坏既有共享？

---

## 机制一：原位零拷贝封层 + 4 KiB 不可变 Radix 块索引 + 同盘 Hardlink 租约

### 1. 原版 AgentENV 的缺口
原版 AgentENV 的 OverlayBD 在 pause/snapshot 时已经支持 `close_seal + restack` 将私有 `upper` 变为最新的只读 LSMT 层，但它面向的是**块设备读取**，存在三个无法支撑跨 VM 内存共享的缺口：
1. **没有面向内存映射的 `4 KiB` 不可变共享块索引**：OverlayBD LSMT 索引面向变长/压缩块读取（含 zstd 跳转表），Guest 内核无法直接按 `4 KiB` 页粒度 O(1)/按需定位宿主机未压缩只读文件中的物理页偏移；
2. **发布时允许跨盘静默复制**：原版 `artifacts.rs` 在跨文件系统发布快照时会静默退回 copy fallback——这会改变宿主机文件的 `(st_dev, st_ino)`，导致不同沙箱映射两份物理上完全不同的文件，物理页共享悄然失效；
3. **缺少独立于块设备的只读来源 FD 租约**：子沙箱直接通过 Firecracker `mmap` 映射只读正文文件，若删除父沙箱或旧快照时提前删掉底层文件，会破坏存活子沙箱的页共享一致性。

### 2. 核心数据结构与机制设计

#### (a) 一次性基础镜像物化（`src/storage/materialize.rs`）
- 首次加载某 OCI 镜像时，将只读 LSMT 基础层一次性展开为 `4 KiB` 对齐、未压缩的只读 native 正文文件与初始 `root.json`；
- 以有序本地元组 `(path, dev, ino, size, mtime_ns)` 作为缓存键存入 `runtime/native-cache/catalog.json`，保证同机启动的所有沙箱共享同一份基础只读 `inode`。

#### (b) 零拷贝原位封层与 `IDAXBLK1` 不可变 Radix 块索引

![零拷贝原位封层与 4 KiB 不可变 Radix 树](./figures/fig4_seal_and_radix.png)

- **并发与持久化屏障**：`idax-native` 对数据正文 FD 统一开启 `O_DIRECT`（与基线公平对齐，避免写入期双重缓存），并维护 `barrier: Arc<RwLock<()>>`：
  - 普通 `READ`/`WRITE`/`DISCARD` 持**共享读锁**并行执行；
  - `FLUSH`/`FUA`/`checkpoint`/`block-root` 持**独占写锁**，确保所有在途写彻底落盘后再封层。
- **原位封层（In-Place Sealing，上图左）**：
  1. 在当前私有 `upper.data` 文件**尾部直接追加** LSMT native index 与 trailer；
  2. 将文件权限设为只读（`0444`），**正文拷贝字节数为 `0`**，且**宿主机 `(st_dev, st_ino)` 与所有数据块的文件偏移纹丝不动**——宿主机页缓存里已预热的页面零损耗延续给后续子沙箱；
  3. 立即为下一代新开一个空白私有 `upper`，所有发布元数据通过 `pending → fsync → rename → dir fsync` 原子落盘（经 10 个崩溃中断边界测试验证）。
- **`IDAXBLK1` 4 KiB 不可变 Radix 块索引与 CoW 路径复制（上图右）**：
  - 每节点固定 `4 KiB`、包含 `512` 条 64-bit 表项（`[63:62] kind` / `[61:54] 8-bit slot` / `[53:0] offset`）；
  - **启动零扫描**：启动或切根时仅通过 `IDAX_NATIVE_BLOCK_ROOT` 下发轻量根描述符与本代覆盖表 `mutable_mask`，**启动发布的文件记录数为 `0`**；
  - **封层 CoW 路径复制**：每次 Checkpoint 仅沿本代改动逻辑块从叶到根新写节点（每代约 `9` 块），未改动子树直接复指旧层节点。

#### (d) 同盘 Hardlink 强约束与 `NATIVE_LEASES` 租约
- `publish_bundle()`（`src/agentenv/idax.rs`）与 `clone_bundle()` 严格使用 `hard_link`，跨文件系统直接返回 `EXDEV` 失败，**绝不静默退回文件拷贝**；
- `image/cache/service.rs` 在 `RuntimeArtifactSet` 生命周期钩子接入 `pin_native` / `release_native`，将全部被引用的正文来源、Radix 节点及旧 binding 只读 FD 存入进程级 `NATIVE_LEASES`，确保父沙箱销毁绝不牵连存活子沙箱或已发布快照。

### 3. 量化验证效果
- **正文零拷贝 + 恒定封层开销**：32 代连续 `64 KiB` 覆写微基准（K3）中，每代仅新写 **9 个** `4 KiB` 索引节点，正文额外拷贝为 **0**，第 8 代与第 32 代封层耗时恒定（`25.43 ms` vs `27.76 ms`）；
- **共享铁证**：P2/E3 逐页 `文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN` 核验中，基础层与历次增量封存层的共享页跨 VM 100% 命中同一宿主机 PFN。

---

## 机制二：复用 `ext4` 的页粒度混合页缓存 + 写时私有化 + 读写分流双窗口

### 1. 原版 AgentENV 的缺口
- 原版 Guest 运行标准 `ext4`，`address_space->i_pages`（XArray）里只能放普通私有 `4 KiB` folio，无法与只读共享内存混存；
- 如果改用类似 OverlayFS 的整文件叠加思路，修改大文件里的 1 个字节就会触发整文件 copy-up；
- 如果把海量小文件直接按原来源偏移映射到 DAX 设备地址空间，Linux 内核按 **`2 MiB` 小节（section）** 分配 `dev_pagemap` `struct page` 元数据（每个 `2 MiB` 区间固定消耗 `512 × 64 B = 32 KiB`）：7 台 VM 分散映射 1,280 个 2 MiB 区间，仅内核元数据就吃掉 `7 × 1280 × 32 KiB = 280 MiB`，直接反噬省下来的文件缓存！

### 2. 核心数据结构与机制设计

#### (a) 混合 `address_space` 与按需两步解析（`native_cache.c` / `native_block.inc`）
- 保留 Guest 原生 `ext4` 负责目录树、权限、文件锁、硬链接与 JBD2 崩溃日志，仅通过 `ext4_inode_operations.idax_map = ext4_idax_map` 暴露逻辑块号；
- 扩展 `address_space->i_pages` XArray，使**同一个文件的不同页可同时存放“普通 `4 KiB` 私有 folio”和“只读共享范围条目（Shared Range）”**（共享下限 `4 KiB`）；
- **两步按需解析**：文件首访未解析区间 → `ext4_idax_map()` 得逻辑块号 → 二分过滤 `mutable_mask` 排除本代写层覆盖区间 → 查不可变 Radix 树并合并相邻连续区间（`< 512 KiB` 小文件一次解析完毕，大文件单次上限 `64 MiB`），结果缓存于 `struct catalog_inode` 避免重复查树。

#### (b) 页粒度就地写时私有化四步协议 + 安全回退边界
当应用对共享区间内的某一页触发 `write()`（`idax_cache_write_begin`）或可写 `mmap` 写保护缺页（`idax_cache_mkwrite`）时：
1. **分配私有页**：分配普通 `4 KiB` Guest folio；若为非整页部分写，先从共享层复制原 `4 KiB` 内容；
2. **切分共享范围**：在 XArray 中把原共享范围沿该页切开，原地换入普通 folio，**其余未改页仍保持共享**；
3. **更新进程页表**：撤销或更新原只读 PTE（严格保留 `MAP_PRIVATE` 已产生的匿名副本语义）；
4. **回落标准块路径**：后续脏页刷盘走标准 `ext4 → virtio-blk → idax-native (O_DIRECT) → 私有 upper`。
- **天然回退边界**（确保正确性零妥协）：`< 4 KiB` 极小文件、稀疏空洞、本代已覆盖脏区间、以及处于 DMA pin / `mlock` / 高引用计数的特殊页，自动走标准 `ext4` 常规页缓存。

#### (c) 按访问模式分流的双窗口机制（`native_short_read.inc` / `native_window.inc` / `page_map.c`）

![原偏移稀疏映射元数据爆炸 vs 读写分流双窗口](./figures/fig5_hybrid_and_windows.png)

- 如上图左所示，Linux 按 `2 MiB` 物理区间分配 `dev_pagemap` `struct page`（每区间固定 `32 KiB`），分散小文件直接按原偏移映射会让 7 台 VM 仅内核元数据就吃掉 `280 MiB`；
- 如上图右所示，IDAX 将 `<512 KiB` 的一次性 `read` 分流至**短期 `read` 窗口**（读完即释，长期元数据 = `0`），将常驻 `mmap` 通过 `genalloc` 按 `4 KiB` 紧凑打包进顶部 **`1 GiB` 窗口**（7 VM 元数据压降至 `3.5 MiB`，**−98.75%**），并配合 `idax.lazy_memmap=1` 按需登记区间。

### 3. 量化验证效果
- **元数据压降近两个数量级（K2 7 VM 分散读微基准）**：每 VM `mmap` 元数据从 `40 MiB` 骤降至 **`0.5 MiB`**（7 VM 从 `280 MiB` 降至 **`3.5 MiB`，−98.75%**），整机总物理 PFN 再降 **13.97%**，完整区间 CPU 降 **37.45%**；
- **应用读写性能几乎零退化**：Firecracker 三仓库端到端实测中，工具 CPU 相对原版 OverlayBD 保持在 **−0.6%～+1.5%**。

---

## 机制三：分支点活跃集合游标交接 + 停机静止态三重校验显式 `ZERO` RAM 回收

### 1. 原版 AgentENV 的缺口
原版 `FirecrackerSandbox::pause_to_dir()` 先暂停 vCPU、再导出所有脏页到增量 RAM LSMT 快照，存在三个致命问题：
1. **无法在停机前清理并交接已封层的私有文件缓存**：新写入文件缓存在父 VM 私有 Page Cache 中，不剥离就会永久进入 RAM 快照并随分叉复制；
2. **全盘扫描找可交接页太慢**：如果交接时遍历镜像内数万个历史文件，停顿随镜像规模线性恶化；
3. **增量 RAM 快照中存在“页复用竞态”与“`ZERO` vs `HOLE` 语义冲突”**：
   - `fsfreeze` 只挡文件系统写，**不挡** Guest 在“上报空闲页 → 暂停 vCPU”窗口内把刚释放的物理页分配给匿名堆/页表并写入新数据——仅凭历史释放记录清零会静默丢数据；
   - 在 AgentENV 的多层增量 RAM LSMT 中，省略范围（`HOLE`）的语义是**继承父层旧页**，如果对回收页只留 `HOLE`，恢复时会从父层把旧文件缓存又读回来！

### 2. 核心数据结构与机制设计

#### (a) 重构公共捕获入口与常驻 Guest Helper 安全契约
- 将 `pause` / `snapshot` / `fork` 统一到重构后的两段顺序：**vCPU 运行中完成冻结、封层、切根、交接、上报空闲页 → 再暂停 vCPU 与持设备锁置 `quiesced=true` → 静止视图导出设备、KVM 与增量 RAM**；
- 只读 `/dev/vda` tools 盘内置静态 musl **`guest-helper`**（`AF_VSOCK :10555`）：启动时预打开 `/` FD、`/dev/idax-control` 和 `checkpoint_flush`，彻底防冻结自锁；**严禁超时自动解冻**——冻结后任何断连或失败均将事务标为 `valid=false`，由 `Orchestrator` 按 `SandboxCaptureError::Terminal` 销毁半成品，绝不放任“磁盘已封层但 RAM 未捕获却继续写入”；恢复解冻前必须经 `restore-transaction` 核验 `tx` 与 `root_generation` 一致。

#### (b) 活跃集合游标与 64 页批次原地交接（`native_catalog.inc`）
- **仅在分支点交接**：线性保存保留热页；仅需要派生子沙箱的分支点执行交接；
- **当前集合游标**：Guest 内核通过 XArray 标记位（`CATALOG_DIRTY` / `CATALOG_ACCESSED` / `CATALOG_RESIDENT`）实时追踪本代触碰过的活跃文件，交接时经 `IDAX_NATIVE_CATALOG_RANGES` 沿 `(ino, page, epoch)` 游标枚举，**用户态逐 inode `open` 次数为 `0`**；
- **单页交接协议（每批 64 页）**：写保护旧 PTE 并同步 TLB → 在 XArray 中将洁净的 `order-0` 普通 folio **原地替换**为指向新只读层的共享范围 → 释放原 Guest 物理页（严格跳过脏页、DMA-pinned、`mlock` 与 `MAP_PRIVATE` 匿名副本）；
- 交接完成后向 `/sys/module/page_reporting/parameters/checkpoint_flush` 写 `1`，同步推进最多 **16 轮** `order=9` 空闲页报告，使 `virtio-balloon` 丢弃页记录到 `GuestRegionMmapExt.discarded` **候选位图**（绝不直接当最终结论）。

#### (c) 静止视图三条件判定与显式 `ZERO` 导出（`src/firecracker/dirty_ranges.inc`）

![静止态三重校验防复用竞态与显式 ZERO vs HOLE 对比](./figures/fig6_handoff_zero_ram.png)

在 vCPU 暂停且设备锁置 `quiesced=true` 后，`append_dirty_ranges()` 用 `pread64` 读取 `/proc/self/pagemap`（绝不触发缺页填充 PTE），对每一页执行严格判定：
$$\text{zeroed} \iff \text{candidate (discarded)} \;\land\; \neg(\text{kvm\_dirty} \lor \text{sw\_dirty}) \;\land\; (\text{PTE}_{[63:62]} == 0\text{，既非 present 也非 swapped})$$
- **三条件全部满足** → 输出 `DirtyMemoryRange { zeroed: true }`，直接复用 OverlayBD 既有的 `SegmentMapping.zeroed` 显式阻断父链回溯（零新格式、100% 复用原版恢复链路）；
- **候选但未满足三条件（说明发生了复用竞态）** → 保守按普通脏页导出并计入 `skipped_zero_pages`，宁可多存 1 页绝不丢 1 字节；
- **非候选且未变脏** → 省略为 `HOLE` 继承父层；`image_offset` 仅累计普通 `GuestMemory`，IDAX aperture 严格不参与。

### 3. 量化验证效果
- **交接查询提速（K1，10,000 历史文件 + 100 待交接文件）**：查询耗时从 `36.750 ms` 降至 **`1.901 ms`（19.3×）**，总 checkpoint 降 **61.6%**；
- **零竞态铁证（P3 复用压测）**：在 `report-free` 后立刻并发重新分配写入 `32 MiB` 匿名内存，精准识别并保守保留 **5,440–6,048 个**瞬间复用页，恢复后 100% 逐字节正确；
- **核心收益（E4 消融）**：仅此闭环即带来 **RAM 增量体积 −71.7%、快照保存耗时 −68.6%、fork 就绪加速 −45.6%、并发恢复总 PFN −56.9%**。

---

## 机制四：DAX 感知选择性后缀 Compaction + 冻结态引用驱逐 + 有界 `NativeBlockGC`

### 1. 原版 AgentENV 的缺口
当 Agent 经历多轮迭代（连续 12 代～300 代覆盖写）时，原版和朴素回收策略撞上双重死结：
1. **纯可达性 GC 会被“微小残留”钉死**：旧层 99.9% 的业务大文件已被后续代数覆盖，只要还留着 `16 KiB` 合法小文件/元数据，或父 VM 内核中仍持有少量旧绑定引用（`refs > 0`），整块 `32 MiB` 旧层就永远无法回收（12 代仅回收 `1.34 MiB`），且超过 256 代会触顶 `8-bit slot` 硬上限；
2. **照搬原版块存储的全后缀合并会撕裂 DAX 物理页共享**：合并重写高存活率热共享层会产生全新的宿主机 `(st_dev, st_ino)`——合并前分叉出的老兄弟沙箱继续映射旧 `inode`，合并后分叉出的新兄弟沙箱映射新 `inode`，导致同一份热数据在宿主机内存里瞬间变成两份（实测额外增加 **`+64 MiB`** 热页重复、拷贝 **`128.5 MiB`**）。

### 2. 核心机制设计（三组件闭环）

![传统全后缀合并撕裂共享 vs IDAX 选择性合并](./figures/fig7_selective_compact.png)

1. **DAX 感知选择性后缀 Compaction（`src/storage/shared_compact.rs`）**：
   - **基础前缀硬保护**：`protected_prefix` 永远保护基础层 `slot 0` 不被重写；
   - **双条件 $O(1)$ 选择性触发**（基于版本根精确维护的 `source_sectors[s]` 与 `node_counts[s]`）：
     - **低存活率碎片条件**：后缀层存活率 `live_bytes / bytes < 0.30` 且可回收死字节之和 `≥ 32 MiB` → **只选中这些低存活碎片层合并，绝不触碰高存活率（如 >95%）的热共享层**，完整守住热层的 `(st_dev, st_ino)` 与老/新兄弟共享；
     - **槽位预算条件**：活跃正文来源或节点文件数达到预算（默认 `max_sources = max_nodes = 24`，远低于 256 上限）时，按存活率从低到高选取后缀合并，彻底突破 256 槽位硬上限；
   - 仅经 `O_DIRECT` 搬运被选中碎片层的可达 `4 KiB` 有效页，CoW 切走 Radix 指针并原子发布新根，独立支持节点文件合并。
2. **冻结态退役绑定驱逐（`src/guest/native_drain.inc`）**：
   - 在冻结态并校验根 `generation`/`epoch` 后，Guest 主动扫描并撤除仅属于已退役来源的只读 XArray 共享条目与文件 PTE；
   - **严格安全边界**：保留脏页、writeback 页与 `MAP_PRIVATE` 匿名 COW，保守跳过 `VM_LOCKED` 以及 TLB flush 后仍被真实 GUP pin 住（如 `vmsplice` pipe）的页面；
   - 驱逐完成后，Broker 对 `refs == 0` 的退役绑定调用 Firecracker `release`，释放宿主机 FD 并复用 aperture 空洞，斩断死来源向子分支传染。
3. **解耦的有界后台 `NativeBlockGC`（`src/agentenv/native_gc.rs`）**：
   - 将 native bundle 生命周期与 AgentENV 的 RAM 祖先链解耦；保护活跃根、guest 读取根、托管快照与在途捕获事务；
   - 每轮有界扫描 `≤ 64` 个候选目录项（默认间隔 `1000 ms`），删除前校验目录身份、`O_NOFOLLOW` 打开、核对 `(st_dev, st_ino)` 并加非阻塞排他 `flock` 后 `unlink` + 批量目录 `fsync`；在 `Runtime::stop()` 接入 `quiesce` 消除结束竞态。

### 3. 量化验证效果
- **12 代连续覆写活链收敛（F2）**：native 磁盘占用从 `386.3` 降至 **`65.7 MiB`（−83.0%）**，正文共享 PFN 从 `205.5` 降至 **`45.5 MiB`（−77.9%）**；
- **对比传统全后缀合并（F3）**：老/新兄弟共存热页重复 **`0 vs 64 MiB`**，搬运数据量 **`0.09 vs 128.46 MiB`（少 1,427×）**，合并耗时 **`13.08 vs 249.62 ms`（快 19.1×）**；
- **极限长链与 GC 稳定性（F4 & C1–C3）**：300 代连续演化活跃来源峰值稳定在 **23 层**（远低于 256 上限）；3,025 步 GC 零错误、单步仅 **`0.61 ms`**；真实 `vmsplice` GUP pin 测试 100% 保守保留零损坏。

---

> **上一篇**：[02. 全生命周期端到端流程图对比](./02-lifecycle-flows.md) · **下一篇**：[04. 次要工程优化、被否决方案与设计权衡（论文 §4 & §6）](./04-secondary-optimizations-and-tradeoffs.md)
