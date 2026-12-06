# IncrementalDAX Round 3 定向排查与优化计划（`window_request` + `pf_fixed` / Host 锁争用）

本计划基于 Round 2 实测剖面制定，目标是直接攻克已收敛出的两个统一主瓶颈：
1. **`window_request`**：占优化后 `Xarray/BPO` handover 耗时的 **60%**（77 次耗时 `54.641 ms`，单次约 `710 µs`），同时在 GRPO 中伴随 **`10,009 – 26,325` 次 `mmio_exits`** 并位列 Guest CPU 增量 Top-3。
2. **`pf_fixed` + Host `queued_spin_lock_slowpath`**：IDAX 触发了 **24–28× 的 KVM `pf_fixed`**（`20,336 – 81,450` 次）和 **`4,494 – 7,835` 次 `tlb_flush`**，直接拉高了 `_copy_to_iter` 停顿与 Host Top-1 增量热点 `queued_spin_lock_slowpath`（`+1.931 pp`）。

请 Codex **一次性连续执行完 Phase 1 → Phase 2 → Phase 3**，最后输出一份完整反馈报告。

---

## 核心执行约束

1. **先拆清、再动手**：Phase 1 先用带调用栈的 `perf -g` 与轻量计数拆清 `window_request` 内部耗时和 `queued_spin_lock_slowpath` 的精确调用栈，再按证据选择对症方案。
2. **严守不退化底线**：不得破坏 durable `FLUSH`/`FUA`、`O_DIRECT`、原位封层与启动零扫描；不得让总物理内存（PFN 并集）、`save`、`restore` 或 `Tool time` 出现明显退化；不得引起 `struct page` 元数据反弹。
3. **保留独立开关**：每项优化提供独立开关便于 A/B 对照；若某项实测无效或引入退化，果断关闭/回退并在报告中如实呈现剖面结论。
4. **验证保持直接轻量**：禁止 SHA256/产物哈希门禁、复杂自定义校验框架和死板百分比卡点；正式性能对照使用 **Canary-3（2 轮中位数，串行交替顺序）** + 1 次 KASAN。

---

## Phase 1：两条主路径的精确拆解（诊断轮次，不改核心逻辑）

### 1.1 拆解 `window_request`（为什么单次 `~710 µs`、GRPO 有 10k–26k 次 MMIO？）

在 `Xarray/BPO`（交接期 77 次调用）与 `Sphinx/GRPO`、`Xarray/GRPO` 上做一次独立诊断采样，拆出：

1. **单次 `window_request` 端到端耗时分布（Guest + QEMU + KVM）**：
   - `qemu_queue_or_bql_ms`：从 Guest MMIO exit 到 QEMU worker/BQL 开始处理的排队时间；
   - `qemu_map_or_ioctl_ms`：QEMU 内部 `mmap`/绑定检查及 KVM ioctl 耗时；
   - `kvm_zap_or_tlb_ms`：窗口替换引发的 EPT zap / 远端 TLB 刷新耗时；
   - `source_io_or_wait_ms`：是否同步触发宿主机读盘、页表预热或其他阻塞等待。
2. **GRPO 运行期 `window_request` 调用画像**：
   - 分别统计来自 **短期 `read` 窗口** vs **紧凑 `mmap` 窗口** 的调用次数；
   - 统计其中 **首次新分配** vs **窗口淘汰后重映射（thrashing）** 的占比。

### 1.2 拆解 `pf_fixed`（20k–81k 次）与 Host `queued_spin_lock_slowpath`

在 `Xarray/GRPO (7)` 与 `Sphinx/GRPO (7)` 上采集两项关键证据：

1. **Host `perf record -g` 调用栈归因**：
   - 明确 `queued_spin_lock_slowpath` 的 **Top-3 精确调用栈**（区分是 KVM `mmu_lock`/TDP MMU 锁、宿主机只读来源的 `filemap`/`i_pages` 锁、还是 QEMU/其他锁）。
2. **`pf_fixed` 分类计数**：
   - 区分 **首次冷缺页（first-touch）** vs **同一 `(source_slot, source_off)` 因窗口淘汰/EPT zap 导致的重复缺页（re-fault）**；
   - 按路径拆分：**短期 `read` 窗口** vs **紧凑 `mmap` 窗口** vs **普通 RAM**；
   - 检查现有邻页预映射实际单次平均映射了多少页（`pages_per_pf_fixed`），确认是被 `4 KiB` 别名边界打断，还是单次预映射跨度偏小。

---

## Phase 2：基于 Phase 1 证据的定向优化（每条线最多选 1 个最对症方案）

### 优化线 A：压缩 `window_request` 开销（同时打 Checkpoint 54.6 ms 与 GRPO `mmio_exits`）

- **情况 A1（若 handover 77 次 `window_request` 的主要耗时是串行 MMIO / BQL 排队 / 逐次 KVM ioctl 往返）**：
  - 实现 **批量窗口请求（Batch `window_request`）**：Guest 在 handover 阶段（以及运行期单次需要多槽位时）将多个窗口请求打包进现有共享缓冲区，**1 次 MMIO 提交整批**；QEMU 侧一次加锁批量完成绑定与更新，避免 77 次串行往返与重复锁/TLB 同步。
- **情况 A2（若 `window_request` 内部主要耗时是同步触发全局/大范围 EPT zap 或冗余同步等待）**：
  - 将 EPT zap 精确收缩到实际被替换的旧槽位范围，并消除非必要的同步等待/冗余刷新。

### 优化线 B：压缩 `pf_fixed` 次数与 Host 锁争用（直接打 GRPO `sys` CPU 差额）

- **情况 B1（若 `perf -g` 显示 `queued_spin_lock_slowpath` 集中在 Host `filemap` 或 KVM `mmu_lock`，且 `pages_per_pf_fixed` 偏小）**：
  - 在 KVM 来源缺页处理中改用 **单次批量取页 + 单次持锁批量填 EPT**（例如一次通过 `filemap_get_folios_contig` 取出相邻已就绪只读 folio，在一次 `mmu_lock`/TDP MMU 操作中批量建立多页只读 EPT，显著降低 7 VM 并发缺页时的锁争用与 `pf_fixed` 总次数）。
- **情况 B2（若 `pf_fixed` 中大量来自窗口淘汰/zap 引起的重复缺页和 `tlb_flush`）**：
  - 优化窗口槽位复用/淘汰策略（避免高频热来源槽位被过早淘汰重映射），在不增加 `struct page` 的前提下直接削减重复 `pf_fixed` 和 `tlb_flush`。
- **情况 B3（若 `pf_fixed` 大量被紧凑 `mmap` 的 `4 KiB` 别名碎片打断连续性）**：
  - 对连续多页只读文件在紧凑窗口中按连续块（如 `64 KiB` 对齐块）分配别名，让一次邻页预映射覆盖完整连续段，减少冷缺页与 `dTLB` miss。

---

## Phase 3：轻量验证与完整反馈报告

### 1. 统一验证清单
- **正确性与安全**：
  - 既有单元测试：`performance/scripts/tests`、`tests/unit`、`lightweight_hints_test.py`、`cargo test --features ublk --bin idax-overlaybd`。
  - 1 次 KASAN：`demand_fanout_lab.py --systems native --profile kasan --stage smoke startup-lifecycle branch checkpoint-faults`。
  - 仓库检查：`python3 scripts/check_git_contents.py --all-history`。
- **性能对照（串行、2 轮中位数、交替顺序 OverlayBD↔IDAX）**：
  - Canary-3：`Xarray/BPO (7)`、`Xarray/GRPO (7)`、`Sphinx/GRPO (7)`。
  - 微基准：`lightweight-k1`、`lightweight-k3`；若改动涉及窗口/紧凑映射，补跑 `lightweight-k2-s7` 确认设备描述内存仍保持 `~0.5 MiB/VM` 无反弹。

### 2. 完整反馈报告模板（Codex 执行完一次性输出）

```markdown
# IncrementalDAX Round 3 根因排查与优化反馈报告

## 1. Phase 1 精确剖面结论
### 1.1 `window_request` 拆解
- Xarray/BPO handover（次均与总计）：`qemu_queue_or_bql_ms` / `qemu_map_or_ioctl_ms` / `kvm_zap_or_tlb_ms` / `source_io_or_wait_ms`
- GRPO 调用来源分布：短期 `read` 窗口 vs 紧凑 `mmap` 窗口；新分配 vs 淘汰重映射比例

### 1.2 `pf_fixed` 与 Host `queued_spin_lock_slowpath` 拆解
- `queued_spin_lock_slowpath` Top-3 精确调用栈（Host `perf -g`）
- `pf_fixed` 分类：首次冷缺页 vs 淘汰/zap 后重复缺页；`read` 窗口 vs `mmap` 窗口；`pages_per_pf_fixed` 均值

## 2. Phase 2 选定的优化方案与改动
- 优化线 A（`window_request`）：[选定方案 / 修改文件 / 开关名；若未改或回退说明原因]
- 优化线 B（`pf_fixed` / 锁争用）：[选定方案 / 修改文件 / 开关名；若未改或回退说明原因]

## 3. 端到端最终性能对比（2 轮中位数：Round 2 优化版基线 vs Round 3）
| 场景 | 指标 | Round 2 基线 | Round 3 | 变化 | 相对同期 OverlayBD |
| :--- | :--- | :---: | :---: | :---: | :---: |
| Xarray / BPO (7) | checkpoint (ms) | | | | |
| Xarray / BPO (7) | handover (ms) | | | | |
| Xarray / BPO (7) | 其中 window_request (ms / 次) | | | | — |
| Xarray / BPO (7) | save (ms) | | | | |
| Xarray / BPO (7) | 平均 restore (ms) | | | | |
| Xarray / BPO (7) | PFN 并集 (MiB) | | | | |
| Xarray / GRPO (7) | Tool time (s) | | | | |
| Xarray / GRPO (7) | Tool CPU (s) | | | | |
| Xarray / GRPO (7) | PFN 并集 (MiB) | | | | |
| Sphinx / GRPO (7) | Tool time (s) | | | | |
| Sphinx / GRPO (7) | Tool CPU (s) | | | | |
| Sphinx / GRPO (7) | PFN 并集 (MiB) | | | | |

## 4. 关键机制指标变化（前后对照）
- `pf_fixed`（Sphinx / Xarray）：___ → ___
- `mmio_exits`（Sphinx / Xarray）：___ → ___
- `tlb_flush`（Sphinx / Xarray）：___ → ___
- Host `queued_spin_lock_slowpath` 增量 pp：___ → ___

## 5. 正确性、微基准与最终结论
- 单元测试 / KASAN / `check_git_contents.py --all-history`：[PASS / FAIL]
- `k1` / `k3`（及 `k2-s7` 如适用）：[关键结果]
- **本轮真实收益与是否达到收口点**：[给出明确判断]
```
