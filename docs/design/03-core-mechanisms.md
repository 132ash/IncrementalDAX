# 第 3 章：主要技术点与具体设计（Core Mechanisms & Optimizations）

> **一句话理解本章**：本章深入拆解支撑 IncrementalDAX 的四大核心机制——① 按需 4 KiB Radix 共享块索引、② 混合页缓存与“短期 read + 紧凑 mmap”双窗口、③ 页级写时私有化与持久化屏障、④ 原生 Checkpoint 封层/交接/恢复闭环——并详细说明 Round 1–3 与 M1.5 中基于根因剖面的迭代优化（含被否决的候选方案）。

---

## 3.1 技术点一：按需 4 KiB Radix 共享块索引与 CoW 路径复制

### 为什么需要按需块索引？
如果启动沙箱时由控制器扫描镜像并推送全部可共享文件列表，不仅启动延迟随文件数线性增长，而且绝大多数冷文件在单次 rollout 中根本不会被访问。IDAX 将“镜像级共享视图”下沉到**块索引层**，实现**启动发布文件记录数为 `0`**。

### 核心数据结构与格式（`IDAXBLK1`）
IDAX 的来源与索引由五个对象协同构成：
1. **封存正文（Sealed Data Source）**：历次 checkpoint 原位封存生成的不可变只读数据文件。保留原有宿主 `inode` 与 payload 偏移，使宿主机页缓存跨版本无缝延续。
2. **4 KiB Radix 索引节点**：每个节点固定 `4 KiB`，包含 **`512` 个 64 位条目**（扇出 = 512，每层索引 9 bit 逻辑块号）。64 位条目的位布局如下：
   ```text
   Bits [63:62]  kind  : 0 = 空洞/不存在, 1 = BODY(正文), 2 = NODE(子节点), 3 = ZERO(零块)
   Bits [61:54]  slot  : 8 位槽位编号 [0..255] → 单根最多 256 个正文来源文件 + 256 个节点文件
   Bits [53:0]   offset: NODE 为 4 KiB 节点页号；BODY 为 512 B 扇区偏移
   ```
3. **版本根（Version Root，`root.json`）**：记录当前版本的根条目、树深度、代次（generation）、虚拟磁盘长度，以及该版本引用的正文来源表与节点文件表。
4. **Guest 根描述（`IDAX_NATIVE_BLOCK_ROOT`）**：控制器在启动/恢复/切根时通过事务接口下发给 guest 的轻量描述符，包含各槽位到 `(binding, generation)` 的绑定关系，以及当前未封层可写覆盖区间表（`mutable_mask`）。
5. **Per-Inode 解析缓存（`struct catalog_inode`）**：挂在 guest `inode` 上，缓存 `inode_generation`、已解析窗口 `[resolved_first, resolved_last]` 与本地脏区间，避免重复查树。

### 按需解析与 CoW 增量演进
- **两步按需解析**：文件首次被访问时，先通过 `ext4_idax_map()` 将文件偏移映射为逻辑磁盘块；再用二分查找过滤掉 `mutable_mask` 中已被本代写层覆盖的区间；最后在只读 radix 树中按逻辑块号直接查出 `(source_slot, sealed_file_offset)`，并在单次遍历中合并连续的相邻区间。
  - **解析有界策略**：单次解析上限 **`64 MiB`**（避免超大文件阻塞当前 I/O）；长度 **`< 512 KiB`** 的文件一次解析完整文件（覆盖代码库中绝大多数源码与配置，避免反复查树）。
- **Checkpoint 时 CoW 路径复制**：封层后，后端存储服务不重建整棵树，仅沿本代修改过的逻辑块路径从叶到根分配并追加新节点，未修改子树直接复指旧版本的只读节点文件。在 32 代连续 `64 KiB` 覆盖写微基准中，**每代仅写入 9 个索引节点，正文额外拷贝为 `0`**，第 8 代与第 32 代 checkpoint 耗时基本恒定（`25.43` vs `27.76 ms`）。

---

## 3.2 技术点二：混合页缓存与“短期 read + 紧凑 mmap”双窗口

### 混合 `address_space`：页级共存
标准 Linux 的文件页缓存（`address_space->i_pages` XArray）只存放普通内存页（folio）。IDAX 扩展了这一结构，使同一个 inode 的 XArray 中可以同时存放**普通 `4 KiB` folio** 与**只读共享范围条目（Shared Range）**。即使一个 `10 MiB` 大文件中间有 `4 KiB` 被改写，其余 `99.96%` 的只读页依然跨 VM 共享，无需整文件 copy-up。

通过 `min_native_bytes=0` 与 `tail_full_page_files=true`，IDAX 将共享下限设为 **`4 KiB`**（单个完整页）。

### 为什么必须区分 `read` 与 `mmap`？—— `struct page` 元数据账本
在 Linux 内核中，为设备物理地址（aperture）登记内存映射元数据（`dev_pagemap`）按 **`2 MiB` 小节（section）** 进行。每 `4 KiB` 页需 `64 B` 的 `struct page`，因此**哪怕只映射了一个 2 MiB 小节里的 1 个 `4 KiB` 页，guest 内核也必须付出 `512 × 64 B = 32 KiB` 的元数据成本**。

若 7 台 VM 各自零散地把分布在 1,280 个不同 2 MiB 区间的小文件按原来源偏移登记进 guest：
$$\text{单 VM 元数据} \approx 1280 \times 32\text{ KiB} = 40\text{ MiB}, \qquad 7\text{ 台 VM 合计} = 280\text{ MiB}$$

针对代码库“海量小文件一次性 `read` + 动态库/数据文件长期 `mmap`”的双峰特征，IDAX 设计了两条互补读路径：

```text
                       Guest 文件只读访问
                              │
           ┌──────────────────┴──────────────────┐
           ▼                                     ▼
   【read / pread 路径】                   【mmap 路径】
  条件: < 512 KiB、单来源完整覆盖、       aperture 顶部预留 1 GiB 连续空间
       无普通页/已有共享条目、未修改       按 4 KiB 粒度连续分配紧凑别名地址
           │                                     │
           ▼                                     ▼
   借用 2 MiB 对齐短期窗口                 把分散在各来源中的小文件页
   直接 copy_to_iter 到用户缓冲区           紧密排布到极少数 2 MiB 小节中
   读完即释放窗口                                 │
           │                                     ▼
           ▼                          7 VM mmap 描述: 280 MiB → 3.5 MiB
   长期 struct page 描述开销 = 0          (单 VM 40 MiB → 0.5 MiB, -98.75%)
```

1. **小文件短期 `read` 窗口（`native_short_read.inc`）**：
   - 满足上述条件的 `< 512 KiB` 文件在 `read`/`pread` 时，不安装任何长期共享条目，而是借用临时来源窗口直接复制到用户缓冲区并立即释放，**长期设备页描述开销为 `0`**。
   - 配合 `tail_read=true`（`native_tail.inc`），完整只读来源覆盖的文件 EOF 有效字节同样可经短期窗口复制；若需安装尾页普通 folio，先复制有效字节并将页内余量清零，再在发布前重新校验 `epoch`、文件长度和脏区间。
2. **1 GiB 紧凑 `mmap` 窗口（`native_window.inc`）**：
   - 在设备 aperture 顶部预留 **`1 GiB`**（`IDAX_WINDOW_BYTES`），通过 `genalloc` 按 **`4 KiB`** 粒度分配紧凑别名地址，把物理来源中高度分散的只读页面密集打包。
   - 当进程 `mmap` 时，guest 通过同步窗口请求（`IDAX_REG_WINDOW`：`MAP` / `UNMAP` / `PREPARE`）让 VMM 将该来源区间 `MAP_FIXED` 映射到紧凑别名 HVA，直接建立指向只读来源的 PTE。
   - **量化效果**（7 VM 分散读微基准 K2）：每 VM mmap 元数据从 `40 MiB` 骤降至 **`0.5 MiB`**（7 VM 从 `280 MiB` 降至 `3.5 MiB`，**−98.75%**），总 PFN 下降 **13.97%**，完整区间 CPU 下降 **37.45%**。

---

## 3.3 技术点三：页级写时私有化、边界回退与持久化屏障

跨 VM 共享的底线是**绝对的分支写隔离**：只读来源永远不可变，每个沙箱的写入只能落在自己的普通页缓存与私有写层。

### 写时私有化四步协议
当应用首次修改一个处于共享范围内的页（经由 `write()` 触发 `idax_cache_write_begin`，或经由可写 `mmap` 触发写保护缺页 `idax_cache_mkwrite`）：
1. **分配私有页**：分配普通 `4 KiB` guest folio；若非整页覆盖写，则先将原只读来源页数据拷贝进新 folio。
2. **拆分共享范围**：在 `i_pages` XArray 中切分原共享范围，移除被写页对应的共享条目并原地换入普通 folio。
3. **更新进程页表**：撤销或改指原有只读来源 PTE（同时严格保留 `MAP_PRIVATE` 已产生的匿名副本语义）。
4. **标准块路径落盘**：后续脏页刷盘完全走标准路径：`ext4 → virtio-blk → ublk → IDAX native 存储服务 → 沙箱私有 OverlayBD upper`。

### 不进入共享路径的安全回退边界
以下场景天然回退到普通 `ext4` 页缓存与块路径，确保正确性零妥协：
- 小于 `4 KiB` 的极小文件与文件末尾不足整页的碎片（未走 `tail_read` 时）；
- 稀疏文件空洞（holes）；
- 已被当前沙箱本地覆盖写的脏区间；
- 处于 **DMA pin**、`mlock` 或持有额外内核引用计数的特殊页面（例如 `download`/`sendfile` 短暂 pin 住的页）。

### Direct I/O 与持久化并发屏障
为保证崩溃一致性与对比公平性，IDAX（与对比基线 OverlayBD 一致）对数据正文 FD 开启 **`O_DIRECT`**（元数据与索引保持 buffered），并在存储服务 `Target` 中维护读写锁屏障 `barrier: Arc<RwLock<()>>`：
- 普通 `READ` / `WRITE` / `DISCARD` 持有**共享读锁**，充分并发；
- `FLUSH`、`FUA`、`checkpoint` 封层、`block-root` 查询则获取**独占写锁**，确保所有在途写请求完整落盘后再推进持久状态。

---

## 3.4 技术点四：原生 Checkpoint、驻留页交接与快速恢复闭环

传统快照只保存“内存 + 磁盘”，却无法让父沙箱新写入的数据在下一代子沙箱间共享内存。IDAX 将**存储封层、索引更新、客户机页交接、内存回收与恢复预热**打通为三阶段闭环：

```mermaid
sequenceDiagram
  autonumber
  participant C as 控制器 / Broker
  participant G as Guest (ext4 + IDAX 驱动)
  participant V as VMM + Host KVM
  participant S as Native 存储服务

  Note over C,S: 阶段一：冻结、原位封层与原子发布
  C->>G: fsfreeze (FIFREEZE / 事务 ID)
  G->>S: 刷出脏页与日志 + FLUSH
  C->>S: checkpoint (获取独占 I/O 屏障)
  S->>S: 尾部追加 native index/trailer 原位封层<br/>打开新 upper + CoW 更新 4 KiB Radix 索引<br/>pending + fsync + rename 原子发布
  S-->>C: 返回新版本根与新只读来源 FD

  Note over C,S: 阶段二：分支点驻留页交接与内存回收（非分支普通保存跳过）
  C->>V: 登记新只读来源 FD + 切换窗口策略 eager=false
  C->>G: 安装新 block-root (0 条历史文件扫描)
  par 并行准备与交接
    C->>V: source-only 并行预读新来源 (MADV_WILLNEED)
  and
    C->>G: 沿 (ino, page, epoch) 当前集合游标枚举驻留页<br/>按 64 页批次写保护、同步 TLB 并交接 clean order-0 folio
  end
  C->>V: finally 恢复窗口策略 eager=true
  C->>G: 触发空闲页报告 (order=9, 最多 16 轮) 归还 guest RAM

  Note over C,S: 阶段三：快照保存与子沙箱快速恢复
  C->>V: 暂停 vCPU + 设备屏障 → 保存设备/KVM/增量 RAM (含显式 ZERO)
  C->>V: 子沙箱加载快照 + 恢复来源 FD/binding + 有界 EPT 预填
  C->>G: 恢复 vCPU + 验证事务/代次后 thaw 解冻
```

### 阶段一：零拷贝原位封层与 10 边界崩溃一致
1. 冻结 `ext4` 并获取存储服务独占 I/O 屏障，排空所有在途请求。
2. **原位封层**：直接在当前私有 `upper.data` 文件尾部追加写入 LSMT native index 与 trailer，设为只读（`0444`），**正文拷贝字节数为 `0`**，且保留原宿主 `inode` 与数据偏移，宿主机已有热页缓存零损耗延续。
3. 打开新的独立 `upper` 承接后续写入，对 4 KiB radix 索引做 CoW 路径复制，通过 `pending → fsync → rename → dir fsync` 原子发布 `snapshot-N.json` 与 `image.json`。
4. 崩溃恢复测试套件显式覆盖上述发布流程中的 **10 个中断边界**，任一点掉电或崩溃均可安全回退。

### 阶段二：按需分页交接、当前集合游标与空闲页报告
- **只在分支点交接**：线性执行的普通 checkpoint 保留 guest 热页，不做无谓页表切换；只有需要派生子沙箱的分支点才执行驻留页交接。
- **当前集合游标（消除全盘扫描）**：Guest 内核通过 XArray 标记位（`CATALOG_DIRTY` / `CATALOG_ACCESSED` / `CATALOG_RESIDENT`）实时追踪本代触碰过的活跃文件，checkpoint 时通过 `IDAX_NATIVE_CATALOG_RANGES` 沿 `(ino, page, epoch)` 游标直接遍历当前集合，**用户态逐 inode `open` 次数为 `0`**。在 10,000 历史文件 + 100 待交接文件微基准（K1）中，查询耗时从 `36.750 ms` 降至 **`1.901 ms`（提速 19.3×）**，总 checkpoint 从 `139.149 ms` 降至 **`53.430 ms`（−61.6%）**。
- **64 页批次安全交接**：`IDAX_NATIVE_INSTALL(IDAX_NATIVE_HANDOFF)` 每批最多处理 64 页，写保护旧 PTE、同步 TLB，仅将洁净的 `order-0` 普通 folio 替换为只读共享范围；严格跳过 DMA-pinned、`mlock`、高引用页，完整保留 `MAP_PRIVATE` 匿名副本。
- **空闲页报告（Free Page Reporting）**：交接后向 `/sys/module/page_reporting/parameters/checkpoint_flush` 写 `1`，同步推进 `order=9`、最多 **16 轮**空闲页报告，将腾空的 guest 物理页立即归还宿主机。

### 阶段三：有界 EPT 预映射、Native BlockGC 与 DAX 感知选择性后缀 Compaction
- **恢复期有界预热**：
  - Host KVM 扩展在 `RET_PF_FIXED` 上提供自适应邻页映射（密度阈值 `dense_hint_bytes = 64 KiB`），并用有界红黑树+FIFO（上限 `4,096` 个区间）记录历史访问热区；
  - 恢复时通过封存 `memfd` 传递热范围批次，并在有界预算内执行 EPT 预填（独立 `idaxfs` 提示预填上限 `2 MiB`；Firecracker M1.5 收口为整机同步预填上限 `128 KiB`，详见 §3.5）。
- **有界版本垃圾回收（`BlockGC` / `NativeBlockGC`）**：
  - 保护活跃磁盘根/沙箱、guest 读取根/活跃 binding、已发布/托管快照及在途捕获事务，每轮最多扫描 **64 个候选文件**（包括非候选目录项在内有界步进），删除前 `O_NOFOLLOW` 打开、二次校验 `(st_dev, st_ino)` 并加非阻塞排他 `flock` 后 `unlink` + 批量目录 `fsync`。
  - 在 `IDAX_sandbox` 中，`native_gc.rs` 将 native bundle 生命周期与 RAM 祖先链解耦，使不再被引用的 native hardlink 及时释放；同时在切根与交接后自动对 `refs == 0` 的退役 binding 调 Firecracker `release`，斩断死来源向子分支传染。
- **破解“活链小残余钉死整块”与 256 槽位上限 —— DAX 感知选择性后缀 Compaction（`shared_compact.rs` + `native_drain.inc`）**：
  - **为什么仅靠 BlockGC 无法回收活链中的大块来源？** 第 $g$ 代写入 `32 MiB` 数据，后续代数把业务大文件全覆盖了，但只要该层里还残留几 KiB 的合法 `ext4` 元数据/小文件（`0 < root.source_sectors[s] << file_sectors`），或者父 VM 内核中仍有极少数共享页持有旧绑定 `refs > 0`，纯可达性 BlockGC 就会被这些小残余永远钉死整块 `32 MiB` 来源文件。
  - **基础前缀保护 + 双条件选择性触发**：严格保护基础镜像 `slot 0`（`protected_prefix`）永不重写，利用 `Root` 精确的 `source_sectors[s]` 与 `node_counts[s]` 在 $O(1)$ 内按双条件触发：
    1. **低存活率碎片条件**：后缀来源存活率 `live_bytes / bytes < 0.30` 且可回收死字节之和 `≥ 32 MiB`——**仅选择这些低存活率碎片层进行合并**，绝不触碰存活率高（如 `> 95%`）的热共享层，完整保留老/新兄弟分支之间的宿主 `(dev, ino)` 物理页共享；
    2. **槽位预算条件**：活跃来源或节点文件达到预算（默认 `max_sources = max_nodes = 24`，远低于 256 硬上限）时按存活率从低到高选取后缀合并，彻底突破 256 槽位硬上限（300 代实测活跃来源峰值仅 23）。
  - **Guest 侧退役绑定驱逐（`native_drain.inc`）**：在冻结态与根 `generation`/`epoch` 校验下，安全撤除仅属于已退役来源的只读 XArray 共享条目与文件 PTE（保留脏页与 `MAP_PRIVATE` 匿名 COW，保守跳过 `VM_LOCKED` 与 TLB flush 后仍被 GUP pin 住的页面），使被合并旧来源的 `refs` 归 0 并立即由 `NativeBlockGC` 回收整块文件。

---

## 3.5 迭代优化之路：从瓶颈剖面到实证收敛（Round 1–3 与 M1.5）

顶级系统设计并非一蹴而就。IDAX 在打通完整功能后，经历了四轮严谨的“**端到端测量 → 精准根因剖面 → 定点优化 → 对比验收（并果断否决退化方案）**”迭代：

### 1. Round 1 归因：排除“查树是 CPU 主因”的误判
- **现象**：18 场景矩阵中，IDAX 工具 CPU 比 OverlayBD 高 `2.0%–15.9%`。
- **验证**：构造旁路缓存砍掉 80%–95% 的 `ext4 + radix` 索引查询，发现端到端工具 CPU **几乎没有下降**。
- **结论**：证明 CPU 增量并不在块索引查询，避免了在错误方向上堆砌复杂旁路缓存。

### 2. Round 2（`handoff_source_only`）：解耦交接期的父 VM EPT 预填
- **剖面发现**：Xarray/BPO 交接耗时 `101.79 ms` 中，`host_source_prep_ms` 高达 `84.54 ms`（其中 `75.34 ms` 是父 VM 上的同步 KVM EPT 预填），长期占用 mapping vCPU，连带拖慢 guest `memremap_pages` 的 `synchronize_rcu_expedited`（`60.9 ms`）。
- **优化手段**：引入 `handoff_source_only=true`，交接期间调用 `x-idax-prefault-data(source-only=true)` 仅校验绑定并提交 `MADV_WILLNEED` 预读，跳过父 VM 的整段 EPT 预填（父 VM 后续访问自然建 EPT，子分支恢复仍完整预热）。
- **实测收益**：Xarray/BPO 交接从 `101.794` 降至 **`91.184 ms`（−10.42%）**，guest RCU 等待从 `61.1 ms` 暴跌至 `2.4 ms`。但剖面同时显示，等待转移到了紧凑窗口请求（`window_request` 从 `15.2 ms` 增至 `54.6 ms`）。

### 3. Round 3（`handoff_lazy_windows`）：交接期局部暂缓窗口 EPT 预填
- **统一时钟剖面发现**：用 `CLOCK_MONOTONIC` 精确对齐 guest/QEMU 后，发现交接期 77 次窗口请求在 QEMU 耗费 `50.362 ms`，其中**同步 EPT 预填独占 `49.393 ms`（98.1%）**！同时，GRPO 工具 CPU 增量的 `67.4%` 来自 guest `sys`（`_copy_to_iter`、`copy_page`、`window_request`），原来源坐标占首次 `pf_fixed` 的 `96.5%–97.5%`，宿主机锁争用中 `queued_spin_lock_slowpath` 有 `65.0%`（Sphinx）/ `80.7%`（Xarray）落在 `__filemap_add_folio`。
- **果断否决的两项候选**：
  - **否决全局按需 EPT（`window_eager_prefault=false`）**：虽把交接压到 `23.79 ms`，却导致 K2 冷 `mmap` 出现 `1,418.90 ms` 严重退化（基线 `289.8–360.3 ms`），紧凑窗口 `pf_fixed` 激增 16–27 倍。
  - **否决提前填充来源 PTE（`MADV_POPULATE_READ`）**：尝试消除 filemap 首次 fault 锁热点，结果 Sphinx / Xarray GRPO 工具 CPU 反而分别恶化 **`+14.0%`** 和 **`+7.6%`**，立刻回退移除。
- **接受的定点方案（`handoff_lazy_windows=true`）**：保持运行期 `window_eager_prefault=true` 不变，仅在 `NativeCatalog.handoff()` 中通过 QMP `x-idax-window-policy(eager=false)` 临时关闭交接期间新紧凑窗口的同步 EPT 预填，并在 `finally` 块中无条件恢复原策略。
- **实测收益**：Xarray/BPO 交接从 `98.083 ms` 骤降至 **`26.394 ms`（−73.09%）**，完整 checkpoint 从 `139.806 ms` 降至 **`102.853 ms`（−26.43%）**，交接期同步窗口预填归 **`0 ms`**，K2 冷 `mmap` 零退化（`354.965 ms`），K1 小交接控制开销仅 `0.35–0.79 ms`。

### 4. M1.5（Firecracker 移植版）：消除 Fork 路径上的秒级等待与预填长尾
- **现象**：M1 移植到 AgentENV/Firecracker 后内存和快照收益显著，但三子并发 fork 就绪耗时是 OverlayBD 的 `2.66× / 3.41×`（early `2213 ms` / late `2816 ms`）。
- **跨进程时间线定位**：
  1. **头号元凶（占捕获后差距 83.3% / 97.0%）**：Firecracker 保存 VSOCK 会注入 transport reset，恢复后首次重连可能收到 transport ACK 却在 guest 重置队列中丢失 `status` 响应；原 `broker.py` 傻等 **1 秒 status 超时 + 50 ms 固定休眠**。
  2. **二号元凶（长尾达 `1.38 秒`）**：`restore-ready` 的同步 EPT 预填上限为 `16 MiB`，单次同步缺页消耗 `189–195 ms` 乃至秒级尾延迟。
- **定点修复（不牺牲任何安全校验）**：
  1. `IDAX_VSOCK_RECONNECT=fast`：捕获后重连改用短尝试预算（20 ms 起步、指数退避至 250 ms，休眠 2→20 ms），握手失败立刻关闭 socket 防 FD 泄漏，保留完整的 `status → restore-transaction (tx + root_generation 校验) → thaw` 协议；
  2. `IDAX_RESTORE_PREFAULT_BYTES=131072`（`128 KiB`）：完整恢复全部来源绑定、VMA 和 KVM hint 元数据，但将同步 EPT 预填预算从 `16 MiB` 收窄至 `128 KiB`，其余按需缺页走 KVM 邻页路径。
- **实测收益**：early fork 从 `2213.26` 降至 **`1101.70 ms`（−50.2%）**，late fork 从 `2815.55` 降至 **`657.62 ms`（−76.6%，反超 OverlayBD 19.6%）**。

### 5. `fork_compact`（Firecracker 移植版）：消除 VSOCK 碎片写、并补齐回收/合并闭环
- **现象与意料之外的根因**：E1 中 `early fork` 仍比 OverlayBD 慢 `+43%–+65%`（`handoff_ns` 高达 `97–492 ms`）。最初仅合并 `prepare-source` RPC 并未提速（Xarray `1157 → 1308 ms`），精细计时揭示来源 RPC 仅 `~8 ms`，真正元凶是 **`guest-helper` 直接向 VSOCK 格式化输出 JSON，1,024 行回复触发了 26,632 次碎片 `write()` 调用**，使 `ranges` VSOCK 往返暴涨至 `253 ms`（内核 ioctl 仅 `4.56 ms`）！
- **定向优化与实证取舍**：
  1. **`IDAX_GUEST_REPLY_BATCH=on`**：helper 先序列化到有界内存缓冲再单次 `write_all`（26,632 次 write 降至 **1 次**），仅此一项即将 Xarray `handoff` 从 `255.3` 压至 **`28.5 ms`**、early fork 从 `1156.9` 压至 **`811.6 ms`**；
  2. **`IDAX_HANDOFF_BATCH=on`**：Firecracker 新增批量 `prepare-source-batch`（同来源相邻/重叠 hint 合并），broker 用单待完成任务线程与 guest `handoff` 并行（避免通用线程池冷启开销），`ranges` 上限提至 1,024 行；在 4,096 小文件高密度负载中来源 RPC 由 `4,104 → 9` 次、端到端 fork 加速 **`18.48%`**；
  3. **`IDAX_BUNDLE_BATCH_SYNC=on` + `IDAX_BROKER_READY_POLL=on`**：bundle `fsync` 由 6 次减为 4 次，broker 就绪轮询由固定 20 ms 改为 1–8 ms 退避；
  4. **实证否决两项负收益候选**：`IDAX_PRE_FREEZE_SYNC=on` 仅将 123 ms 等待移到冻结前、总时延反而上升（`937.9 ms`）；`IDAX_NATIVE_QUEUES=2` 使 `FIFREEZE` 恶化至 `238.1 ms`，均默认关闭；
  5. **补齐存储回收与合并闭环**：落地 `NativeBlockGC` + `native_drain.inc` + `shared_compact.rs`（详见 §3.4 阶段三），F2 12 代活链 native 磁盘降 **`83.0%`**、正文 PFN 降 **`77.9%`**，F3 对比全后缀合并消除 `64 MiB` 热页重复与 `1,427×` 写放大，300 代压测突破 256 槽位硬上限。

### 6. `rust_broker`（进程内 Rust Broker、合并启动与 VSOCK 共享预算）
- **现象与两层根因**：`fork_compact` 后 Xarray `early fork` 的 `capture_ns`（`403 ms`）已快于 OverlayBD（`444 ms`），剩余落后集中在子沙箱恢复侧：
  1. **每沙箱 Python 冷启动（~102–114 ms early / ~56–58 ms late）+ 4 并发 Python 进程内存**：`broker_process_start` 占 `136–160 ms`，其中真实初始化仅 `~34–37 ms`；
  2. **VSOCK 重连的 180 ms 指数悬崖**：首轮 B1 时间线暴露原 `fast` 策略（`20→40→80→160 ms`）下 `handshake` 与 `status` 各拿一份独立满额超时，单次 `attempt 3` 即可消耗 `102 ms`、整段重连达 `181 ms`。
- **定向收口**：
  1. 将 `broker.py`/`control.py` 下沉为 AgentENV 进程内 Rust 模块（`broker.rs`/`broker_io.rs`/`broker_capture.rs`，默认 `IDAX_BROKER_IMPL=rust`，保留 `python` 对照），同步 I/O 走 `spawn_blocking`，`OwnedFd` RAII 保证 `server` FD 零泄漏；
  2. `idax-native native-serve-hybrid --ready-fd 0`（`IDAX_NATIVE_COMBINED_START=on`）合并初始化与服务为单进程并用 `CLOEXEC` 管道替代 `ublk.json` 轮询，将 `broker` 内部启动压至 **`29–36 ms`**；
  3. 修复 `fast` VSOCK 重连为**单次 attempt 共享截止时间 + 平坦探测序列 `[15, 15, 20, 25, 35, 50, 100, 250] ms`**（安全协议不变），彻底消除 180 ms 悬崖。
- **实测收益（B1-vsock）**：四组 `early fork` 全部快于 Python（**−4.3% 至 −16.4%**），Xarray `early` 两组均追平/反超 OverlayBD（`820.3 vs 820.6 ms`、`793.2 vs 804.2 ms`），Sphinx `late` 正式反超 OverlayBD（`477.1 vs 482.3 ms`），Sphinx/Prettier `early` 差距压至仅 `+13.9%–14.8%`，且移除 4 个 Python 进程后多组总 PFN 与内存积分同步净降。

---

## 3.6 十一大核心机制速查总表

| 优化机制 | 解决的核心瓶颈 | 关键参数 / 阈值 | 核心实测收益 |
| :--- | :--- | :--- | :--- |
| **1. 按需 Radix 块索引** | 启动全盘扫描与全量索引重建 | 4 KiB 节点 / 512 扇出 / 启动 `0` 记录 / 单次解析 `≤64 MiB` | 32 代仅写 9 节点/代，正文零拷贝 |
| **2. 1 GiB 紧凑 `mmap` 窗口** | 稀疏映射导致 `struct page` 爆炸 | Aperture 顶部 1 GiB / 4 KiB 别名 | mmap 元数据 `40→0.5 MiB/VM`（−98.75%）；总 PFN −13.97% |
| **3. 小文件短期 `read` 窗口** | 海量小文件读堆积长期设备描述 | `<512 KiB` 单来源未修改文件 | 长期设备页描述为 `0` |
| **4. 当前集合游标查询** | Checkpoint 扫描全量历史文件 | XArray 标记 + `(ino, page, epoch)` 游标，0 次打开 | 查询 `36.75→1.90 ms`（19.3×）；ckpt −61.6% |
| **5. 分支页交接 + 空闲页报告** | 新写入跨分支无法共享与 RAM 残留 | 64 页批次 / `order=9` 最多 16 轮 | child 首扫 `626→165 ms`（3.8×） |
| **6. 有界 EPT 预映射与邻页预取** | 恢复冷缺页风暴 vs 无界预填慢 | 64 KiB 密度阈值 / 独立 `2 MiB` 或 FC `128 KiB` 预算 | 独立版 restore −13.5% 至 −35.9% |
| **7. 有界 `BlockGC` / `NativeBlockGC`** | 无引用层空间泄漏与全量 GC 停顿 | 每轮最多 64 候选 / 四类 Root / inode 校验 + `flock` | 32 代覆写 0 积压；FC 3025 步 0 错误，单步 ~0.6 ms |
| **8. 交接期来源准备 + 局部窗口策略（R2/R3）** | 交接期同步 EPT 预填占 98.1% | `handoff_source_only` + `handoff_lazy_windows` | Xarray/BPO 交接 `98.1→26.4 ms`（−73.1%） |
| **9. 显式 `zeroed` RAM + 快速重连 + 缓冲批处理（M1/M1.5/`fork_compact`）** | RAM 膨胀、1 s 重连竞态与 26k 次 VSOCK 碎片写 | Pagemap+Dirty 联合判定 / `fast` 重连 / `REPLY_BATCH` + `HANDOFF_BATCH` | RAM 增量 −71.7%；Xarray `early` 降至 `859.7 ms`（`+10.1%`）、独立 `late` **−10.3%** |
| **10. DAX 感知选择性后缀 Compaction + 退役绑定驱逐（`fork_compact`）** | 活链小残余钉死整块、256 槽位上限与传统合并破坏 DAX 共享 | `protected_prefix` / `max_sources=24` / `min_liveness=0.30` / `drain_retired` | 12 代 native 磁盘 **−83.0%**、正文 PFN **−77.9%**；比全后缀合并少 **64 MiB** 热页重复与 **1427×** 写放大；300 代突破 256 槽位 |
| **11. 进程内 Rust Broker + 合并启动 + VSOCK 共享预算（`rust_broker`）** | 每子 Python 冷启（~102–130 ms）、4 进程内存与 180 ms 重连悬崖 | `IDAX_BROKER_IMPL=rust` / `native-serve-hybrid --ready-fd` / 共享 `attempt_deadline` | broker 启动降至 `29–36 ms`；Xarray `early` & Sphinx `late` 追平反超 OBD；三仓库 PFN 与内存积分净降 |

---

> **上一篇**：[第 2 章：核心挑战与系统整体架构](02-challenges-and-architecture.md) · **下一篇**：[第 4 章：设计取舍、系统局限与演进方向](04-tradeoffs-and-limitations.md)
