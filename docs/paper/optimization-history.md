# IncrementalDAX 项目重要优化与演进历史梳理

本文基于仓库完整提交历史（`6a9fbf8e` 至 `9144e21c`，共 106 次提交）以及当前默认构建 `standard-kvm-batched-report`（`946901b4`）的源码与验证记录，系统梳理项目做过的所有重要优化、各自解决的具体问题、实测效果、当前生效状态以及在 HPDC ’27 论文中的归属位置。

---

## 一、项目整体演进的六个阶段

| 阶段 | 代表提交 | 核心目标与关键转折 |
| :--- | :--- | :--- |
| **1. 早期私有池原型（A1–A14、P12–P20）** | `d76b91d1`–`92572d01` | 验证“原位封层 + 跨进程/跨 VM 共享只读 DAX”的可行性；通过独立 tmpfs 写池实现极短暂停，但暴露了维护两套私有页状态与双份正文的复杂度与内存开销。 |
| **2. 转向原生 `ext4` 混合页缓存与块索引（Native + Round 1–3）** | `8aafdcb5`–`013cfe32` | **架构定型转折点**：放弃独立写池，将共享范围直接融入 `ext4` 原生 `i_pages` XArray；引入按需 4 KiB CoW 基数块索引（`IDAXBLK1`）、懒 2 MiB `dev_pagemap`、紧凑 `mmap` 窗口、小文件短期 `read` 窗口与交接期 `eager=false`。 |
| **3. Firecracker / AgentENV 移植与长程 GC（M1 / M1.5 / `fork_compact` / `rust_broker`）** | `9f242d4c`–`e62dfda0` | 将 IDAX 完整移植至 AgentENV + Firecracker，对外零 API 变更；实现单 `KVM_MEM_READONLY` 孔径、暂停屏障显式 `ZERO` 导出、**DAX 感知选择性压实 + 客机退役排空 + 有界 `NativeBlockGC`**、进程内 Rust Broker、`native-serve-hybrid` 合并启动、128 KiB 有界恢复预填与 VSOCK 共享截止时间重连。 |
| **4. 去除宿主 KVM 补丁，全面转向标准 KVM（`standard-kvm`）** | `9838113c`–`fd30a424` | **可部署性转折点**：关闭定制宿主 KVM 扩展（`host_source=off`），基于标准 `KVM_PRE_FAULT_MEMORY` 重建按需流式预填与最长连续段优先恢复；同步打磨稀疏 `pagemap` 扫描、按字扫描脏位图、RAM 并行回读、加速 RCU 等一系列保存/恢复路径开销。 |
| **5. 写索引交接、定向归还与重访过滤（`indexed` → `stream`）** | `522a9b64`–`ba5f5826` | 用**代内 64 页稀疏写位图**（`handoff_mode=3`）替代全驻留目录扫描与逐页日志，将交接查询开销压至毫秒级；引入同步 MMIO 定向归还（`discard_handoff`）接通 Firecracker 显式 `ZERO`；加入**重访过滤与已交接页快路径**消除随机读提示风暴。 |
| **6. 无泄漏共享读路径与分批空闲页报告（`shared-reads` → `batched-report`）** | `2d0cbfb8`–`9144e21c` | **当前最新版本**：彻底堵住 `splice`、封存 EOF 尾页、空洞、`fadvise` 向私有页缓存回退的隐蔽泄漏；同时恢复私有文件 Linux 原生自动预读与脏前缀短路；加入检查点与后台低阶空闲碎片分批报告（保留原生 2 s 合并延迟）。 |

---

## 二、按问题域分类的重要优化清单

状态说明：**`默认生效`** = 当前默认构建 `standard-kvm-batched-report` 中开启；**`可选/专项`** = 代码完整保留且已验证，需显式开关或用于特定配置；**`已演进替代`** = 历史上起过关键作用，后被更优机制取代。

### A. 增量共享基础架构（解决“如何基于 AgentENV 实现跨代增量共享”）

| 编号 | 优化 / 机制 | 解决了什么具体问题 | 关键实现与源码 | 实测效果 / 关键证据 | 当前状态 | 论文归属 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A1** | **放弃私有写池，转向 `ext4` 原生混合页缓存与页级 CoW** | 早期私有池路线需要维护自有写回、回收和双份正文，内存比 OverlayBD 还高 ~134 MiB 且私有写性能差；传统静态 DAX + OverlayFS 修改 4 KiB 触发整文件 copy-up | 同一 inode `i_pages` XArray 并存共享 `native_entry` 与普通 `folio`；写入时伙伴分裂只拆修改页，整页覆写跳过旧读（[native_cache.c](../../idaxfs/linux/idax/native_cache.c)） | 私有写接近原生 `ext4`；局部改写仅私有化被写页，其余 99%+ 页保持共享 | `默认生效` | **§3.1 基础架构** |
| **A2** | **原位封层 + 按需 4 KiB CoW 基数块索引（`IDAXBLK1`）** | 朴素方案每检查点重制只读 pmem 镜像耗时 ~3 s 且丢失存活进程；启动时推送全盘可共享文件列表则随文件数线性变慢 | 复用 AgentENV 原位封层保留宿主机 `(dev, ino)` 与偏移（`payload_copy_bytes=0`）；仅沿修改路径 CoW 更新 512 路基数树，启动发布文件记录数为 `0`（[agentenv.patch](../../idaxfs/dependencies/agentenv.patch)、[native_block.inc](../../idaxfs/linux/idax/native_block.inc)） | 32 代连续覆盖每代仅写 ≤9 索引节点、正文拷贝 0 B，第 8 与 32 代耗时恒定（25.4 vs 27.8 ms） | `默认生效` | **§3.1 基础架构** |
| **A3** | **标准 KVM 单只读 memslot 孔径 + 懒 2 MiB `dev_pagemap`** | 每文件注册独立 memslot 会耗尽 KVM 槽位；早期版本依赖修改宿主 KVM 内核（`KVM_IDAX_SOURCE`）难以部署；整段 64 GiB 孔径预建 `struct page` 会消耗 1 GiB/VM 元数据 | Firecracker 预留单个 `KVM_MEM_READONLY` 64 GiB 孔径（位于 `GuestMemory` 外，不进 RAM 快照），经 `SCM_RIGHTS` + `MAP_PRIVATE\|PROT_READ` 绑定封存 FD；客机按需登记 2 MiB `dev_pagemap`（[idax.rs](../../IDAX_sandbox/src/firecracker/idax.rs)、[page_map.c](../../idaxfs/linux/idax/page_map.c)） | 完全运行于**标准未修改宿主 KVM**、无需物理 PMEM；单 VM `memslots` 恒为 1 | `默认生效` | **§3.1 基础架构 / §5 实现** |

---

### B. 减轻 Checkpoint 与恢复开销（Checkpoint & Restore Plane）

| 编号 | 优化 / 机制 | 解决了什么具体问题 | 关键实现与源码 | 实测效果 / 关键证据 | 当前状态 | 论文归属 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **B1** | **代内稀疏写集位图索引交接（`handoff_mode=3`）** | 仅靠按需映射时，热命中分支永不缺页，与淘汰重读分支分裂为双份物理帧（Maven 诊断 1,575/1,575 全部异帧）；但全驻留目录扫描的检查点耗时随历史工作集线性膨胀，逐页日志（`mode=2`）元数据又偏大 | 缓冲写与可写缺页仅在 64 页窗口稀疏位图置位，页淘汰/布局失效自动撤销；封层提交新根后**仅遍历本代写集位图**原位换绑，支持软预算 `IDAX_HANDOFF_BUDGET_US`（[native_handoff.inc](../../idaxfs/linux/idax/native_handoff.inc)、[native_candidates.inc](../../idaxfs/linux/idax/native_candidates.inc)） | 对比全驻留扫描（C4 4 次发布）：访问 inode **41,713 → 24**、查询耗时 **49.32 → 2.12 ms（−95.7%）**、交接总时延 **−46.1%**；对比逐页日志峰值元数据 **3.22 MiB → 50.8 KiB（−98.4%）** | `默认生效` | **§4.1 挑战一·技术 1** |
| **B2** | **同步定向归还 + Firecracker 暂停屏障三条件显式 `ZERO` 导出** | 即使客机完成页缓存交接并释放旧 folio，该 GPA 仍在本代 KVM 脏位图中，增量 RAM 快照仍会把旧文件字节重复导出；而盲目跳过已释放 GPA 会因暂停前页框被复用引发静默数据损坏 | 交接替换后客机持有旧页，经全局 TLB 刷洗与独占核查后同步 MMIO 报告 VMM 丢弃（私有文件恢复区先 `MAP_FIXED` 换匿名映射）记为候选；vCPU 暂停静止屏障上读 `/proc/self/pagemap` 联合核验三条件后输出 OverlayBD `SegmentMapping.zeroed`（[native_discard.inc](../../idaxfs/linux/idax/native_discard.inc)、[dirty_ranges.inc](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc)） | C4 4 次发布新增 RAM 导出 **1,263.4 → 481.5 MiB（−61.9%）**；E4 消融开启 `zeroed` 使 RAM 增量 **−71.7%**、save **−68.6%**、fork 就绪 **−45.6%**，复用探针零损坏 | `默认生效` | **§4.1 挑战一·技术 2** |
| **B3** | **交接期懒 EPT + 批量流水线 RPC + 批同步发布** | 交接期间若同步预填父 VM EPT，预填独占窗口耗时 98.1%（49.4/50.4 ms）；早期逐条 VSOCK/VMM RPC（1,024 行触发 26,632 次 `write()`）与逐文件目录 `fsync` 拖慢保存 | 交接期临时 `eager=false`（`finally` 恢复）；`IDAX_GUEST_REPLY_BATCH` 缓冲单次写出；`IDAX_HANDOFF_BATCH` 合并 1,024 条 `prepare-source-batch` 并与 guest `handoff` 流水线重叠；`IDAX_BUNDLE_BATCH_SYNC` 将目录 `fsync` 从 6 次减为 4 次（[broker_capture.rs](../../IDAX_sandbox/src/agentenv/broker_capture.rs)、[main.rs](../../IDAX_sandbox/src/guest-helper/src/main.rs)） | `fork_compact` 将 `handoff` 压至 ~23 ms；VSOCK 回复写入系统调用从 26,632 次降至 1 次 | `默认生效` | **§4.1 / §5 实现** |
| **B4** | **稀疏 `pagemap` 读取、按字扫脏图与 RAM 并行回读** | 暂停后全量遍历整机 `pagemap` 与逐页扫描脏位图、串行读回临时 RAM 导出文件拉长了保存关键路径 | 仅对存在候选的区间稀疏读 `pagemap`、按 64-bit 字扫描脏图、跳过已报告空闲页链表、独占 RAM 导出文件并行回读（[sparse.patch](../../IDAX_sandbox/src/firecracker-standard/sparse.patch)、[words.patch](../../IDAX_sandbox/src/firecracker-standard/words.patch)、[ram_publish.rs](../../IDAX_sandbox/src/agentenv/ram_publish.rs)） | 共同收窄与原生 AgentENV 在标准 KVM 上的保存/恢复差距 | `默认生效` | **§5 实现** |
| **B5** | **进程内 Rust Broker、合并启动、VSOCK 共享截止时间重连与加速 RCU** | 每沙箱拉起 Python Broker 进程带来冷启动延迟与额外常驻内存；分离式 `native-init`+`native-serve` 轮询耗时；保存 VSOCK 触发 transport reset 后旧 50 ms 轮询偶发 181 ms 重连悬崖 | 将 Broker 迁入 AgentENV 进程内 Rust（`spawn_blocking` + RAII `OwnedFd`）；`native-serve-hybrid --ready-fd` 单进程合并初始化与服务；平坦探测序列共享单次截止时间；客机启用 `rcupdate.rcu_expedited=1`（[broker.rs](../../IDAX_sandbox/src/agentenv/broker.rs)、[combined.rs](../../IDAX_sandbox/src/storage/combined.rs)） | 四组 `early fork` 较 Python 快 **4.3%–16.4%**，Xarray `early` 追平/反超 OverlayBD，Sphinx `late` 反超 OverlayBD | `默认生效` | **§5 实现** |

---

### C. 减轻运行时开销：内存泄漏、元数据放大与访存时延（Runtime Execution Plane）

| 编号 | 优化 / 机制 | 解决了什么具体问题 | 关键实现与源码 | 实测效果 / 关键证据 | 当前状态 | 论文归属 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **C1** | **全入口无泄漏共享 VFS 读路径（`splice`/尾页/空洞/`fadvise`）** | 真实 Agent 工具大量使用 `cp`/`shutil`（`splice`）、小尾页、稀疏空洞与 `fadvise(WILLNEED)`；Linux 标准 VFS 在这些入口会把共享文件物化或分配为私有客机页缓存，造成隐蔽内存爆炸（早期 C4 三路 `splice` 泄漏 **600.55 MiB** 源页副本！） | `splice_read` 经 `copy_splice_read → read_iter` 走有界管道缓冲（永不物化源页）；未改封存 EOF 尾页经现有只读窗口截断复制（`catalog_read_tail`，不建尾页 folio）；空洞经 `idax_read_hole` 直接填零；`fadvise(WILLNEED)` 转为共享区间激活（[shared-reads.patch](../../idaxfs/linux/idax/standard-kvm/shared-reads.patch)、[light-read.patch](../../idaxfs/linux/idax/standard-kvm/light-read.patch)） | 双 VM 专项核验：**23,055 / 23,055** 源页 100% 同帧且**普通源页插入为 0**，复制目标仍私有隔离 | `默认生效` | **§4.2 挑战二·技术 1** |
| **C2** | **私有/共享预读解耦与脏前缀短路** | 为防止普通预读把冷共享区间拉入私有缓存而一刀切禁用 `mm/readahead.c`，导致私有新写文件的顺序扫描退化 ~20×（8 MiB 扫描从 15 ms 暴涨至 324 ms）；纯私有热读也承受无谓块树查询 | 恢复 Linux 原生自动预读服务于私有文件；对完全落在本代已脏前缀内的缓冲读直接短路，跳过基数树查找与临时区间表；共享区间以 4,096 页分段激活覆盖大 `readv`（[light-read.patch](../../idaxfs/linux/idax/standard-kvm/light-read.patch)、`native_ra_build`） | 8 MiB 私有文件扫描从 **282.7 / 324.1 ms 恢复至 17.3 / 14.7 ms（提速 ~20×）**，同时保持 0 私有源页插入 | `默认生效` | **§4.2 挑战二·技术 1** |
| **C3** | **重访过滤流式预取与标准 KVM 有界恢复预填** | 归还旧 RAM 后且在标准未修改 KVM 上，子分支首次顺序访问面临 4 KiB EPT 缺页放大（早期 C4 全库重读交付工具 2.11→4.47 s）；但恢复时盲目预填 16 MiB 会浪费大量未读页（Ruff 仅 **8.7%** 写页被重读）并引发 195 ms–1.38 s 长尾；运行时对已交接页重访反复发读建议又造成 VM-exit 风暴（SQLite 每图 **63.4k 次**） | 对已交接完整页对齐单页读走快路径跳过重复解析；仅对**首次消费的冷顺序流**推进预测窗口并通过标准 `KVM_PRE_FAULT_MEMORY` 有界预填；恢复期按**最长连续段优先**在 `IDAX_RESTORE_PREFAULT_BYTES`（默认 **128 KiB**）预算内预填（[stream.patch](../../idaxfs/linux/idax/standard-kvm/stream.patch)、[prefault.rs](../../IDAX_sandbox/src/firecracker-standard/prefault.rs)、[restore.patch](../../IDAX_sandbox/src/firecracker-standard/restore.patch)） | SQLite PaTR 读提示从 **63,400 降至 983 次**、工具均值 **484 → 441 ms**；消除恢复期 16 MiB 大预填长尾 | `默认生效` | **§4.2 挑战二·技术 2** |
| **C4** | **小块空闲页分批报告（保留原生 2 s 延迟）** | Linux 默认 `page_reporting_order=6`（256 KiB）；索引交接逐页释放的 4 KiB 帧以及工具退出释放的碎片匿名内存滞留在低阶伙伴链表中，无法归还宿主机从而抬高整组峰值 | 保持常规释放通知门槛（order=6）与原生 2 s 合并延迟不变，仅在首次索引交接后的检查点刷洗与后台轮次（每轮 1/4 低阶链表预算）把**已经空闲**的低阶碎片归还宿主机，不驱逐活跃缓存（[free-report.patch](../../idaxfs/linux/idax/standard-kvm/free-report.patch)、[live-report.patch](../../idaxfs/linux/idax/standard-kvm/live-report.patch)、[batched-report.patch](../../idaxfs/linux/idax/standard-kvm/batched-report.patch)） | 显著压低 C4 末波与整组峰值内存，且未引入 0.5 s 激进间隔的整图墙钟退化（评测消融中单列归因） | `默认生效` | **§5 实现 / §6.5 独立消融** |
| **C5** | **顶部 1 GiB 紧凑 `mmap` 窗口与 `< 512 KiB` 短期 `read` 窗口** | 在海量极度分散的小文件 `mmap`/`read` 场景中，按原来源偏移以 2 MiB 小节登记 `dev_pagemap` 会产生严重的 `struct page` 元数据放大（32 KiB/小节，7 VM 分散读达 40 MiB/VM） | `< 512 KiB` 单来源小文件经短期读窗口直接拷贝不建持久 `struct page`；离散 `mmap` 页紧凑打包入孔径顶部 1 GiB 别名池（`genalloc`）（[native_window.inc](../../idaxfs/linux/idax/native_window.inc)、[native_short_read.inc](../../idaxfs/linux/idax/native_short_read.inc)） | `idaxfs` 7 VM 微基准（K2）元数据从 **40 MiB 降至 0.5 MiB/VM（−98.75%）**，总 PFN −13.97% | `可选/专项`（默认 Firecracker 评测构建关闭，以 `lazy_memmap` + `catalog_read_tail` 为主） | **§5 实现简述（注明可选）或留作讨论** |

---

### D. 多代演化与长程垃圾回收（Multi-Generation Evolution & GC Plane）

| 编号 | 优化 / 机制 | 解决了什么具体问题 | 关键实现与源码 | 实测效果 / 关键证据 | 当前状态 | 论文归属 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **D1** | **DAX 感知选择性压实（保护基底 + 低活率/预算双触发）** | 仅靠可达性 GC 无法回收活链中被极小元数据/小文件钉死的整块大层（12 代仅能回收 1.34 MiB），且超 256 代触顶基数树槽位硬上限；但传统全后缀压实合并所有层生成新 inode，**立刻摧毁老/新分支的热页共享** | 保护基础镜像 `slot 0`；按精确活扇区比（`< IDAX_COMPACT_MIN_LIVENESS`，默认 `0.30` 且死空间 `≥ 32 MiB`）或来源/节点数上限（默认 `24`）**仅精选低存活层搬迁活页**（零页转 `ZERO`），**未入选高活层原位保留 `(dev, ino, offset)`**（[shared_compact.rs](../../IDAX_sandbox/src/storage/shared_compact.rs)） | B3 对照全后缀压实：拷贝量 **128.5 → 0.11–0.12 MiB**、热页重复 **64.0 → 0 MiB**、老/新分支热页共享 **0 → 16,384（100% 保留）**、capture 耗时 **428–471 → 232–238 ms** | `默认生效` | **§4.3 挑战三·技术 1（GC）** |
| **D2** | **压实延迟首迁与跨分支搬迁提示复用** | 分叉后的多个兄弟分支若各自对同一低活祖先层触发压实，会各自写出一份内容相同但 inode 不同的压实文件，导致兄弟分支间失共享并造成重复压实写放大 | 对 `nlink > 1` 仍被共享的层支持一次自然封层延迟（`can_defer`）；维护带 CRC32C 与排他文件锁的每源搬迁游程提示表，兄弟分支直接硬链接复用已有压实输出体（[relocation.rs](../../IDAX_sandbox/src/storage/relocation.rs)） | 独立版本回收实验（Ruff）少读约 46%，并保持兄弟压实输出共享同一 inode | `可选/专项`（代码完整内置，受 `IDAX_COMPACT_DEFER` / `IDAX_COMPACT_REUSE_DIR` 控制） | **§4.3 挑战三·技术 1 延伸** |
| **D3** | **客机退役绑定安全排空 + VMM 零引用释放** | 压实切换新根后，客机 `i_pages` XArray 与进程 PTE 仍可能残留旧绑定引用，导致 Firecracker 孔径槽位与旧宿主文件被永久钉死；而粗暴撤销又会破坏在途 GUP pin（如 `vmsplice`）或 `VM_LOCKED` 映射 | 冻结态下仅扫描驱逐不属于新根活跃 `(binding, generation)` 集合的共享条目并撤销 PTE，遇到 GUP pin 或 `VM_LOCKED` 严格保守跳过；仅当 VMM 槽位 `refs == 0` 才释放映射与槽位（[native_drain.inc](../../IDAX_sandbox/src/guest/native_drain.inc)、[idax.rs](../../IDAX_sandbox/src/firecracker/idax.rs)） | 12 代实验每代 `retired_pins = 0`，压实后旧槽位及时清空、无一例 GUP 崩溃 | `默认生效` | **§4.3 挑战三·技术 2（GC）** |
| **D4** | **有界后台 `NativeBlockGC` + 生命周期解耦（`BundleGuard`/`flock`）** | 多代分叉后过期层文件与快照产物持续堆积磁盘；且原生 DAX 包寿命短于增量 RAM 祖先链，同步全目录清理又会阻塞在线请求或与并发停止/发布竞态 | 单线程有界后台回收（每步限扫 **64 项**、间隔 1 s）；捕获/发布持事务锁排除扫描；校验目录与文件 `(dev, ino)` 并试加非阻塞排他 `flock` 保护 `NATIVE_LEASES`；`BundleGuard` 解耦原生包与 RAM 链，停止时先 `quiesce()`（[native_gc.rs](../../IDAX_sandbox/src/agentenv/native_gc.rs)） | 12 代连续覆写实验（B3）：磁盘稳态收敛在 **~65.3–65.9 MiB**（关闭回收 ~387.7 MiB）、正文 PFN 稳态 **~45.7 MiB**，GC 单步中位 **0.66–0.85 ms**，0 错误 | `默认生效` | **§4.3 挑战三·技术 2（GC）** |

---

### E. 历史上验证后主动放弃 / 回退的方案（避免在论文中误述，并可作设计取舍依据）

| 被放弃/回退方案 | 放弃原因（实测教训） | 最终替代方案 |
| :--- | :--- | :--- |
| **早期 tmpfs 私有写池路线（P17–P20）** | 维护独立私有页状态与双份正文开销高，四 VM 总内存仍高于基线 | 原生 `ext4` 混合页缓存（A1） |
| **定制宿主 KVM 扩展（`KVM_IDAX_SOURCE`）** | 需要编译替换宿主机内核，云/HPC 生产部署门槛高 | 标准 KVM + `KVM_PRE_FAULT_MEMORY` 重访过滤预填（A3 + C3） |
| **读后立即回收干净页（`dax-scan`）** | 对重复扫描同一私有文件的负载造成严重二次缺页回退 | 仅报告已空闲低阶块，不主动驱逐活跃缓存（C4） |
| **0.5 s 激进空闲页合并延迟** | 峰值略降但频繁打断工具执行、拉长 C4 整图墙钟 | 恢复 Linux 原生 2 s 延迟（`batched-report`） |
| **全驻留扫描 / 逐页写回日志（`handoff_mode=0/2`）** | 全扫描随历史工作集膨胀（41,713 inode）；逐页日志占 3.22 MiB 元数据且钩子重 | 64 页窗口稀疏写集位图（`handoff_mode=3`，B1） |
| **16 MiB 恢复同步大预填 / 全局关闭窗口 `eager`** | 16 MiB 预填造成 195 ms–1.38 s fork 长尾且浪费 91% 未读页；全局关 `eager` 导致冷 `mmap` 退化 1.42 s | 交接期临时 `eager=false` + 恢复期 128 KiB 最长段优先有界预填（B3 + C3） |
| **预冻结强制 `sync` / 多队列 `ublk`（2 队列）** | 实测均劣化端到端时延 | 保持关闭 / 单队列默认配置 |
