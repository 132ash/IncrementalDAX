# IncrementalDAX 根因排查与定向优化执行计划（Round 2 · Codex 版）

本计划基于上一轮实验的核心教训制定：上一轮已证伪三个直觉假设（`order=9` 空闲页报告仅占 `1.7 ms`；砍掉 80%–95% 的 `ext4_map_blocks` 与 `radix` 查询并未降低端到端工具 CPU；`short_read` 窗口 setup 仅占工具 CPU `0.2%–0.55%`）。

因此，本轮严格遵循 **“先剖面定位真热点 → 再按证据选定单一对症方案 → 统一轻量验证并输出完整报告”** 的三阶段流程。禁止在未拿到实测热点归因前盲目改写核心路径。

---

## 核心执行约束

1. **先证据，后改码**：Phase 1 只做无侵入采样与细粒度阶段计时，必须先输出“CPU 差额 Top 热点”和“handover 内部子阶段拆解”，再进入 Phase 2。
2. **禁止历史踩坑**：
   - 不再重做 `(ino, i_generation)` 共享旁路表（已证伪）；
   - 不再引入会拖慢 guest 交接的延迟释放/二次检查重队列，也不强行替换仅耗时 `1.7 ms` 的早停 `order=9` 回收；
   - 不做 per-CPU 短期窗口 setup 缓存（setup 仅 `< 0.6%`）。
3. **无副作用底线**：任何改动不得削弱 durable `FLUSH`/`FUA` 与 `O_DIRECT` 语义，不得让总物理内存（PFN 并集）、`save`、`restore` 或 `Tool time` 出现明显退化；若实测无效或产生退化，果断回退并在报告中如实呈现根因数据。
4. **验收保持直接轻量**：禁止 SHA256/产物哈希门禁、复杂自定义校验框架和死板百分比卡点；最终性能对照统一跑 **Canary-3（每场景 2 轮取中位数，避免单 pair 波动误判）** + 1 次 KASAN。

---

## Phase 1：精准根因剖面（只采样与拆解，不改架构）

在干净的当前仓库基线上，分两条线完成精确归因：

### 1.1 排查“工具 CPU 增长”的真实来源（`Sphinx/GRPO 7` 与 `Xarray/GRPO 7`）

对比相同环境下的 **IDAX vs OverlayBD**，回答以下 4 个量化问题：

1. **`user` CPU vs `sys` CPU 拆分**：
   - 分别统计工具进程的 `user` 时间和 `sys`（内核态）时间。
   - 判断多出来的 CPU 主要在**内核态**（如缺页、拷贝、锁、系统调用）还是**用户态**（如 4 KiB 紧凑映射导致的 TLB/Cache miss 放大）。
2. **Guest + Host 函数级热点差值（`perf`）**：
   - 在 `Sphinx/GRPO`（CPU 差额比例最显著）和 `Xarray/GRPO` 上，分别对 IDAX 与 OverlayBD 采集 guest 内核/用户态以及 host 侧的 `perf record`（或 `perf stat` 硬件事件：`cycles`、`instructions`、`dTLB-load-misses`、`iTLB-load-misses`、`LLC-load-misses`、`page-faults`）。
   - 输出 **IDAX 相对 OverlayBD 增量最大的 Top-10 函数/路径**。
3. **Host KVM VM-Exit 与 EPT 缺页统计**：
   - 采集运行前后的 `/sys/kernel/debug/kvm`（或 `kvm_stat`）增量：`exits`、`ept_violation` / `pf_fixed`、`mmio_exits`、`hypercalls`、`tlb_flush`。
   - 核实 IDAX 是否比 OverlayBD 触发了成倍增加的 EPT violation 或 VM-Exit。
4. **重点核查上轮暴露的嫌疑点——`short_read` 的 `copy_to_iter`（上轮占 Sphinx 工具 CPU `7.02%`）**：
   - 拆分 `copy_to_iter` 耗时高是因为：（a）访问期间触发了大量 EPT fault / 宿主缺页等待，还是（b）同一 VM 85%–90% 的高频重复读小文件在不断重做跨层拷贝（对比 OverlayBD 命中 guest page cache 后的纯内存读）？

### 1.2 排查“Checkpoint / Handover 高开销”的真实来源（`Xarray/BPO 7` 与 `lightweight-k1`）

上轮数据表明 `Xarray/BPO` 的 `handover` 约 `103–110 ms`，但 `order=9` 报告仅 `1.7 ms`。在 checkpoint 路径加入极轻量的阶段时间戳（仅 checkpoint 触发，零读写热路径开销），把这 `100+ ms` 彻底拆干净：

| 子阶段 | 测量内容 |
| :--- | :--- |
| `cursor_scan_ms` | 沿 `inode/page/epoch` 游标收集当前集合的耗时 |
| `pte_unmap_tlb_ms` | 页表写保护 / 解除映射与 TLB 刷新的耗时 |
| `folio_replace_ms` | 迁出 clean `order-0` folio 并安装共享范围的耗时 |
| `ioctl_control_ms` | guest 控制脚本与内核/QEMU 之间的控制面往返与批次切换耗时 |
| `host_source_prep_ms` | 宿主机侧来源准备、预读或 EPT 预映射准备耗时（是否与 guest 串行阻塞） |
| `order9_reclaim_ms` | 原有 `order=9` 空闲页报告耗时 |
| `durable_seal_ms` | 冻结写回 + 后端原位封层 + 索引发布耗时 |

---

## Phase 2：按实测根因选定对症方案（Evidence-Driven）

Codex 根据 Phase 1 抓出的 **Top-1 真实热点**，从下方决策分支中选择**最对症的 1–2 项**实施（每个维度最多选 1 项主优化，不叠无关特性；保留独立开关便于 A/B 对照）：

### 分支 A：针对「工具 CPU 增长」的对症方案

- **若热点是 EPT violation / 宿主缺页次数过高（含 `copy_to_iter` 或 `mmap` 触发的大量小粒度缺页）**：
  - 在 KVM 来源缺页路径优化**按需批量预映射**（围绕缺页偏移一次映射同一连续来源区间的相邻已就绪页，例如按 `64 KiB` / `256 KiB` 有界预填 EPT），直接砍掉高频 VM-Exit，不增加 guest `struct page`。
- **若热点是 `short_read` 高频重复读导致的重复跨层拷贝（`copy_to_iter` 纯拷贝占比高，且热点小文件工作集很小）**：
  - 增加**受严格内存上限约束的热点小文件自适应晋升**（例如仅当同一小文件在短时间内被同一 VM 重复 `read` 超过阈值、且每 VM 晋升配额硬顶在如 `4–8 MiB` 时，才允许其进入普通 guest page cache 或常驻快速路径），既大幅削减 85%–90% 重复读的 CPU 开销，又把内存增量锁死在极小范围内。
- **若热点是 `user` CPU / TLB miss 升高（源于 1 GiB 紧凑 `mmap` 窗口按 `4 KiB` 打散破坏连续性与大页对齐）**：
  - 在紧凑窗口分配器中，对长度较大且在来源中连续的只读文件（如 `.so`、大二进制/数据文件）优先按连续对齐块（如 `64 KiB` 或 `2 MiB` 对齐子区）分配别名，减少 `4 KiB` 碎片带来的 TLB/EPT miss。
- **若 `perf` 指向某个具体的 guest/host 内核锁竞争或高频辅助函数**：
  - 直接针对该具体热点函数做局部无锁化/快路径精简。

### 分支 B：针对「Checkpoint / Handover 高开销」的对症方案

- **若热点是 `host_source_prep_ms` 与 guest 交接串行等待，或 `ioctl_control_ms` 往返过多**：
  - 扩大单次批量控制提交并让 host 侧来源准备/预读与 guest 侧交接真正并行流水化，消除串行气泡。
- **若热点是 `pte_unmap_tlb_ms`（高频局部 TLB 刷新）**：
  - **在不改变现有 folio 即时释放路径和 `order=9` 回收逻辑的前提下**，仅在安全的批次边界合并 TLB 刷新（绝不引入上轮导致 `k1` 变慢 47 ms 的延迟持有与二次检查重队列）。
- **若热点是 `folio_replace_ms` 或锁争用**：
  - 按 `perf` 指向的精确瓶颈优化批量 XArray/mapping 更新（减少逐页加解锁）。
- **若 `durable_seal_ms` 占绝对大头且已逼近底层持久化 `FLUSH`/`FUA` 物理下限**：
  - 不牺牲持久化语义，在报告中明确给出各子阶段耗时占比与物理下限结论，避免做徒劳的微调。

---

## Phase 3：精简验证与完整反馈报告

### 1. 验证清单（直接、无噪音）
全部修改完成后，统一跑一轮干净验证：
- **功能与内存安全**：
  - 既有单元测试：`performance/scripts/tests`、`tests/unit`、`lightweight_hints_test.py`、`cargo test --features ublk --bin idax-overlaybd`。
  - 1 次 KASAN：`demand_fanout_lab.py --systems native --profile kasan --stage smoke startup-lifecycle branch checkpoint-faults`。
  - 仓库规范：`python3 scripts/check_git_contents.py --all-history`。
- **性能对照（串行、干净环境、每场景 2 轮取中位数）**：
  - Canary-3：`Xarray/BPO (7)`、`Xarray/GRPO (7)`、`Sphinx/GRPO (7)`（同时输出绝对值与相对 OverlayBD 比值）。
  - 相关微基准：`lightweight-k1`、`lightweight-k3`（如动了窗口/mmap 补跑 `lightweight-k2-s7`）。

### 2. 必须输出的完整反馈报告模板

请 Codex 一次性执行完 Phase 1 → Phase 2 → Phase 3 后，按以下格式输出完整报告：

```markdown
# IncrementalDAX Round 2 根因排查与优化反馈报告

## 1. Phase 1 根因剖面结论（改代码前的实测事实）

### 1.1 工具 CPU 增长归因（IDAX vs OverlayBD）
- **user / sys CPU 拆分**：
  - Sphinx/GRPO：IDAX (`user=___s, sys=___s`) vs OverlayBD (`user=___s, sys=___s`)
  - Xarray/GRPO：IDAX (`user=___s, sys=___s`) vs OverlayBD (`user=___s, sys=___s`)
- **KVM / 硬件事件关键差值**：`ept_violation` / `exits` / `dTLB-load-misses` / `iTLB-load-misses` / `page-faults`（列出 IDAX vs OverlayBD 对比）
- **Top-10 增量热点函数（`perf` 差值）**：[按占比从高到低列出函数名与增量占比]
- **`short_read` `copy_to_iter` 根因定性**：[EPT fault 主导 / 重复读拷贝主导 / 其他]

### 1.2 Checkpoint / Handover 内部耗时拆解（Xarray/BPO 7 轨迹 & k1 1,000 pending）
| 子阶段 | Xarray/BPO (ms / 占比) | k1 1,000 pending (ms / 占比) |
| :--- | :---: | :---: |
| `cursor_scan_ms` | | |
| `pte_unmap_tlb_ms` | | |
| `folio_replace_ms` | | |
| `ioctl_control_ms` | | |
| `host_source_prep_ms` | | |
| `order9_reclaim_ms` | | |
| `durable_seal_ms` | | |

## 2. Phase 2 选定的优化方案与改动摘要
- **针对工具 CPU 选定的方案**：[说明为何基于 Phase 1 证据选择该方案 + 改动文件 + 开关名]
- **针对 Checkpoint 选定的方案**：[说明为何基于 Phase 1 证据选择该方案 + 改动文件 + 开关名]
- **如某项经实测判定无需修改或已回退**：[如实说明原因]

## 3. 端到端最终性能对比（2 轮中位数：本机基线 vs 优化后）
| 场景 | 指标 | 基线 | 优化后 | 变化 | 相对 OverlayBD |
| :--- | :--- | :---: | :---: | :---: | :---: |
| Xarray / BPO (7) | checkpoint (ms) | | | | |
| Xarray / BPO (7) | handover (ms) | | | | |
| Xarray / BPO (7) | save (ms) | | | | |
| Xarray / BPO (7) | 平均 restore (ms) | | | | |
| Xarray / BPO (7) | 总物理内存 PFN (MiB) | | | | |
| Xarray / GRPO (7) | Tool time (s) | | | | |
| Xarray / GRPO (7) | Tool CPU (s) | | | | |
| Xarray / GRPO (7) | 总物理内存 PFN (MiB) | | | | |
| Sphinx / GRPO (7) | Tool time (s) | | | | |
| Sphinx / GRPO (7) | Tool CPU (s) | | | | |
| Sphinx / GRPO (7) | 总物理内存 PFN (MiB) | | | | |

## 4. 正确性与微基准结果
- 单元测试（Python + Rust） / KASAN / `check_git_contents.py --all-history`：[PASS / FAIL]
- `lightweight-k1` / `lightweight-k3`（及必要的 `k2-s7`）：[关键数据]

## 5. 结论与下一步建议
- **本轮真实解决的瓶颈**：[1-2 句]
- **剩余无法轻易压缩的物理下限或 Top-1 剩余瓶颈**：[结合优化后的最新剖面给出判断]
```
