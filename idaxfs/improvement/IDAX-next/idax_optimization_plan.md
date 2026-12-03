# IncrementalDAX 端到端优化执行方案（Codex 一次性执行版）

本文档面向 Codex 一次性连续执行：按 **Step 0 → Step 1 → Step 2 → Step 3A（数据判断）→ Step 3B（按需执行）→ 最终汇总** 的顺序推进。每步结束后只需做**极简、直接的快速自检**（确认编译、基础正确性和方向有效即可继续），无需中途暂停等待人工介入；全部完成后输出一份**完整反馈报告**（模板见 [IDAX-TEST-AND-ACCEPTANCE.md](https://www.google.com/search?q=IDAX-TEST-AND-ACCEPTANCE.md)）。

---

## 核心原则（保持简单、不引入新瓶颈）

1. **不破坏既有基础能力**：不改 `ext4` 盘上格式与 `fsync`/日志逻辑，保持原位封层（额外正文复制为 `0`）与启动零扫描（启动发布文件记录数为 `0`）。
2. **元数据保持轻量**：共享旁路缓存全宿主机只占 1 份只读共享内存，不按分散 `2 MiB` section 登记 `struct page`，避免引入明显的查询或元数据内存开销。
3. **每步可独立开关**：每项优化保留简单开关（如命令行参数或模块参数），方便对照与回退；旁路缓存作为纯加速提示，任意不命中直接回退现有两级查询。
4. **遇到故障原地处理**：若某步出现编译失败、基础测试失败或核心指标明显恶化，先原地修复；若某项优化经实测收益微弱或引发退化，可保持开关默认关闭并在最终报告中如实说明原因。

---

## Step 0：快速锁定基线

在 `idaxfs/` 目录下加载环境，确认当前代码和基础测试能跑通，并采集一次初始基线（Canary-3：`Xarray/BPO 7`、`Xarray/GRPO 7`、`Sphinx/GRPO 7`），供最终报告前后对比：

```bash
source env.sh
/usr/bin/python3 linux/idax/prepare.py
cargo test --features ublk --bin idax-overlaybd
```

---

## Step 1：批量 PFN 直报 + 冻结期单次 TLB 刷盘

### 目标与思路
解决分支保存时 `order-0` 交接与 `order=9`（2 MiB）空闲页报告的粒度错配，以及每 64 页一次 TLB 同步过碎的问题（当前 Xarray/BPO 交接占 `110.1 ms`）。

### 实现要点
1. **Guest 内核（`page_map.c`、`native_cache.c`、`idax_hints.h`）**：
   - 在冻结期的分支页交接中，沿现有 `inode/page/epoch` 游标批量完成所有可转换 clean `order-0` folio 的 PTE 写保护与共享范围替换（继续跳过 DMA pin、`mlock`、额外引用页，保留 `MAP_PRIVATE` 匿名副本）。
   - **合并 TLB 刷新**：取消每 64 页一次的局部 TLB 同步，整轮交接结束后执行**一次全局 TLB 刷新**。
   - **批量 PFN 直报**：在交接释放 `order-0` folio 时，把释放的 4 KiB GPA（连续页合并为区间）写入一块固定共享缓冲区，交接结束时一次性通知 QEMU，**跳过 `order=9` 的 16 轮空闲页报告**。
   - 保留开关 `--reclaim-mode {direct-pfn, order9-legacy}`（默认 `direct-pfn`）。
2. **QEMU / KVM（`idax.c`、`native_hints.inc`）**：
   - 收到直报批次后，按 GPA 合并相邻区间，直接对对应 HVA 批量执行 `madvise(MADV_DONTNEED)`（若为文件后端 RAM，保持与现有空闲页报告一致的回收方式）。
3. **轻量计数输出**：记录 `handover_ms`、`tlb_flush_count`、`reclaimed_4k_pages`、`host_madvise_ms`、`order9_rounds`。

### 快速自检（通过即自动进入 Step 2）
- 跑 `cargo test` + `demand_fanout_lab.py --systems native --stage smoke branch`；
- 确认 `order9_rounds == 0`、交接耗时比基线下降且内存无明显反弹，直接进入 Step 2。

---

## Step 2：只读 `(ino, i_generation)` 共享旁路缓存（Fast-Path Sidecar）

### 目标与思路
同源 VM 首访冷文件时，重复走 `ext4_map_blocks → 4 KiB radix 树` 带来了工具 CPU 增量（最高 `1.16×`）。用一张**跨同源 VM 只读共享、定长、零指针追踪、O(1) 探测**的扁平哈希表，让干净的单区间文件一次查表直接拿到 `(source_slot, source_off, len_pages)`。

### 实现要点（严格控制查询与元数据内存开销）
1. **紧凑定长开放寻址哈希表（32 B/条，单缓存行装 2 条）**：
   ```c
   struct idax_sidecar_entry {
       u64 ino;            // ext4 inode 号（0 表示空槽）
       u32 i_generation;   // ext4 inode 代次，防复用串读
       u16 source_slot;    // 只读正文来源槽位（0..255）
       u16 flags;          // 标志位（如单区间完整覆盖）
       u64 source_off;     // 封存只读来源中的起始字节偏移（4 KiB 对齐）
       u32 len_pages;      // 文件覆盖的完整 4 KiB 页数
       u32 reserved;       // 对齐填充
   };
   ```
   - **只收简单文件**：仅收录**洁净、未修改、单一连续来源区间覆盖**（`>= 4 KiB`）的文件；多区间碎片文件直接跳过不收录，避免变长溢出结构，走现有两级查询回退。
   - **低内存、零 `struct page` 膨胀**：负载因子约 `0.5 – 0.65`（10,000 个文件约 `512 KiB`，全宿主机所有同源 VM 共享这一份只读物理页）；整体只读共享映射进 guest，不按分散 `2 MiB` section 登记 `struct page`。
2. **增量生成与回收（Rust 存储服务 + Python 控制器）**：
   - 基础镜像生成基础只读旁路表；checkpoint 时不扫描历史文件，仅针对本代当前集合生成增量更新（可采用“最多 2 层查询：当前 delta 表 + 基础表”或直接合并为紧凑只读表），随 `block-root` / `snapshot-N.json` 发布，并纳入 `BlockGC` 回收。
3. **Guest O(1) 查表与写失效（`native_cache.c`、`native_catalog.inc`）**：
   - 首访一个未建缓存且本地无修改的 inode 时，用 `(inode->i_ino, inode->i_generation)` 计算 64-bit 混合哈希，在线性探测步长 `<= 4` 内查表并校验 `ino`、`i_generation` 与 `i_size`；命中则直接跳过 `ext4_map_blocks` 与 radix 树查询；未命中立刻回退原路径。
   - 任何 `write`、可写 `mmap`、`truncate`、`fallocate` 或 `unlink`/重建，直接在内存中给该 inode 标脏/绕过旁路表，彻底避免串读。
   - 保留开关 `--sidecar {on, off}`（默认 `on`）。
4. **轻量计数输出**：记录 `sidecar_size_kib`、`sidecar_host_pfn_mib`、`sidecar_hits / lookups`、以及 `ext4_map_blocks` / `radix` 调用次数变化。

### 快速自检（通过即自动进入 Step 3A）
- 跑 `demand_fanout_lab.py --systems native --stage smoke branch`，确认旁路表有真实命中且写/截短同一文件后读回内容正确；
- 确认旁路表内存占用轻量后，直接进入 Step 3A。

---

## Step 3A：小文件访问特征快速摸底（决定是否做 Step 3B）

先不改代码，用一个小脚本结合现有 `strace` 数据和短期窗口（`native_short_read.inc`）轻量计时，快速回答两个事实问题：
1. `< 512 KiB` 文件中，**同一 VM 重复 `read` 同一文件**的比例是多少？相邻小文件落在同一 `2 MiB` 来源切片的局部性高不高？
2. 短期 `read` 窗口里，**窗口建立/切换控制开销（`short_read_setup_ns`）** vs **纯数据复制（`short_read_copy_ns`）** 各占多少，在总工具 CPU 里是不是显眼的大头？

### 自主决策
- **值得做（执行 Step 3B）**：短期窗口的建立/切换开销在总工具 CPU 中占比明显，且 `2 MiB` 切片局部性较好。
- **不值得做（跳过 Step 3B）**：短期窗口控制开销本身占比很小（大部分时间都在不可避免的 `copy_to_user` 上），则直接跳过 Step 3B，把摸底数据写入最终反馈报告即可。

---

## Step 3B（仅 Step 3A 确认值得时执行）：无 `struct page` 的 Per-CPU `PFNMAP` 切片缓存

- 为每个 vCPU 预留少量（如 4–8 个）无 `struct page` 的 `2 MiB` 只读 `PFNMAP` 槽位（LRU 替换，不占 guest RAM，不增加 `struct page`）。
- 短期 `read` 命中本 CPU 已缓存的 `(binding, generation, source_slot, aligned_2m_off)` 时，直接按偏移 `copy_to_user`，省去窗口切换与锁开销；checkpoint / `generation` 变化时自动失效。
- 保留开关 `--short-read-cache {percpu, legacy}`（默认 `percpu`）。

---

## 最终收尾：统一验证与输出完整报告

全部步骤执行完毕后，按 [IDAX-TEST-AND-ACCEPTANCE.md](https://www.google.com/search?q=IDAX-TEST-AND-ACCEPTANCE.md) 执行一次**统一的最终验证**（既有单测 + 1 次 KASAN 跑通 + Canary-3 最终跑分 + `check_git_contents.py --all-history`），并一次性输出完整的反馈报告供复盘和判断下一阶段优化方向。
