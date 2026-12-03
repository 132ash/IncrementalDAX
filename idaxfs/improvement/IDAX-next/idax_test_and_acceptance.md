# IncrementalDAX 测试验证与完整反馈报告规范

本文档与 [IDAX-OPTIMIZATION-PLAN.md](IDAX-OPTIMIZATION-PLAN.md) 配套。遵循“**中间验证极简直接、最终汇总一次出全**”的原则：Codex 连续执行完整计划，最后只需跑一轮精简但高信息量的统一验证，并按模板输出**一份完整反馈报告**即可。

> **明确禁止的无效验收步骤**：不要引入 SHA256 文件校验、产物哈希门禁、复杂自定义校验框架或大量 corner-case 测试脚本；只复用项目既有测试与精简场景，直接看功能正确性和核心指标。

---

## 1. 两级验证策略（直接、集中、低噪音）

### 第一级：每步开发后的快速自检（几分钟内跑完，不翻车就继续）
不需要为每步写复杂的专用测试套，也不用每步重跑完整基准，只做两件最直接的事：
1. **基础功能不崩**：
   ```bash
   cargo test --features ublk --bin idax-overlaybd
   python3 demand_fanout_lab.py --systems native --stage smoke branch
   ```
2. **肉眼可见机制生效**：
   - Step 1 后：确认 `order9_rounds == 0`、`tlb_flush_count` 降为个位数、`handover_ms` 确实下降。
   - Step 2 后：确认旁路表有真实命中（`sidecar_hits > 0`），且写/截短同一文件后读回内容正确。
   - Step 3A 后：看统计结果直接决定做不做 Step 3B；若做了 Step 3B，确认 `smoke branch` 通过。

### 第二级：全部做完后的统一最终验证（一次跑完，生成完整报告）

1. **正确性与内存安全（各跑一次）**：
   ```bash
   source env.sh
   /usr/bin/python3 -m unittest discover -s performance/scripts/tests -v
   /usr/bin/python3 -m unittest discover -s tests/unit -v
   /usr/bin/python3 performance/scripts/lightweight_hints_test.py
   cargo test --features ublk --bin idax-overlaybd

   # KASAN 全生命周期与故障恢复（确保无越界/UAF）
   python3 demand_fanout_lab.py \
     --systems native \
     --profile kasan \
     --stage smoke startup-lifecycle branch checkpoint-faults

   # 仓库规范校验
   python3 scripts/check_git_contents.py --all-history
   ```

2. **关键性能对照（Canary-3 + 2 项相关微基准）**：
   仅跑最能说明问题的 **3 个端到端场景**（与仓库原基线同环境：关闭 KSM、开启正文 `O_DIRECT` 与 durable `FLUSH`/`FUA`）：
   - **`Xarray / BPO (7 轨迹)`**：直接检验分支保存前处理（`checkpoint_ns` / `handover_ms`）、`save_ns`、`restore` 和总内存。
   - **`Xarray / GRPO (7 轨迹)`**：直接检验冷文件首访与 `Tool CPU`（原基线 `1.16×`）是否压下来。
   - **`Sphinx / GRPO (7 轨迹)`**：直接检验密集小文件 Python 负载的 `Tool CPU`（原基线 `1.16×`）与总内存。
   - **相关微基准**：`lightweight-k1`（交接/查询）、`lightweight-k3`（32 代增量索引与 GC 零积压）；若实施了 Step 3B，补跑 `lightweight-k2-s7` 确认设备元数据仍保持 `0.5 MiB/VM` 无反弹。

---

## 2. 验收判断原则（务实导向，不设死板卡点）

不强求机械的固定百分比，重点看四个事实：
1. **正确与安全**：所有既有单元测试与 KASAN 跑通，无串读、无数据损坏、无 GC 积压。
2. **目标问题缓解**：`Xarray/BPO` 的 `handover_ms` / `checkpoint_ns` 有实质下降；`Xarray/GRPO` 与 `Sphinx/GRPO` 的 `Tool CPU` 有实质回落。
3. **无明显副作用**：总物理内存（PFN 并集）、`save_ns`、`restore` 时延和 `Tool time` 与优化前持平或更好；旁路表在宿主机只占轻量内存且不增加 `struct page`。
4. **瓶颈清晰可见**：通过埋点数据能直接看出“省下来的时间去了哪、剩下的最大头还在哪”，方便决定下一轮优化方向。

---

## 3. 最终完整反馈报告模板（Codex 执行完毕后统一输出）

请 Codex 在跑完整个计划后，直接按以下结构输出**一份完整报告**：

```markdown
# IncrementalDAX 优化执行完整反馈报告

## 1. 执行总览
- **Step 1（批量 PFN 直报 + 单次 TLB 刷盘）**：[已完成 / 已回退 + 一句话结论]
- **Step 2（只读 `(ino, i_generation)` 共享旁路缓存）**：[已完成 / 已回退 + 一句话结论]
- **Step 3A（小文件特征摸底）与 Step 3B 决策**：[已执行 Step 3B / 跳过 Step 3B + 一句话数据依据]
- **改动文件清单**：[按内核 / QEMU / Rust / Python 简要列出]
- **新增运行时开关**：[列出开关名与默认值]

## 2. 端到端核心指标对比（优化前 Step 0 基线 vs 最终优化后）
| 场景 | 指标 | 优化前（本机基线） | 优化后（最终） | 变化 |
| :--- | :--- | :---: | :---: | :---: |
| Xarray / BPO (7) | checkpoint_ns (ms) | | | |
| Xarray / BPO (7) | 其中 handover_ms (ms) | | | |
| Xarray / BPO (7) | save_ns (ms) | | | |
| Xarray / BPO (7) | 平均 restore (ms) | | | |
| Xarray / BPO (7) | 总物理内存 PFN (MiB) | | | |
| Xarray / GRPO (7) | Tool time (s) | | | |
| Xarray / GRPO (7) | Tool CPU（相对 OverlayBD） | | | |
| Xarray / GRPO (7) | 总物理内存 PFN (MiB) | | | |
| Sphinx / GRPO (7) | Tool time (s) | | | |
| Sphinx / GRPO (7) | Tool CPU（相对 OverlayBD） | | | |
| Sphinx / GRPO (7) | 总物理内存 PFN (MiB) | | | |

## 3. 各机制诊断数据（用于判断是否彻底解决 & 定位剩余瓶颈）
- **Step 1（交接与回收）**：
  - `tlb_flush_count` = ___，`order9_rounds` = ___，`reclaimed_4k_pages` = ___，`host_madvise_ms` = ___
  - `lightweight-k1` checkpoint 耗时：优化前 ___ ms → 优化后 ___ ms
- **Step 2（旁路缓存）**：
  - `sidecar_size_kib` = ___ KiB，`sidecar_host_pfn_mib` = ___ MiB
  - `sidecar_hit_rate` = ___%（Xarray/GRPO） / ___%（Sphinx/GRPO）
  - `ext4_map_blocks` 与 `radix` 查询次数变化：___
  - `lightweight-k3`（32 代）：额外正文复制 = ___，GC 积压 = ___
- **Step 3A / 3B（小文件画像）**：
  - `< 4 KiB` vs `4–512 KiB` 读调用/字节占比：___
  - 同一 VM 重复读比例 = ___%，`2 MiB` 切片局部命中率 = ___%
  - `short_read_setup_ns` 占总工具 CPU = ___%，`short_read_copy_ns` = ___
  - （如执行了 Step 3B）`lightweight-k2-s7` mmap 描述内存 = ___ MiB/VM，setup 耗时变化 = ___

## 4. 正确性与安全校验结果
- 既有单元测试（Python + Rust）：[PASS / FAIL]
- KASAN（`smoke startup-lifecycle branch checkpoint-faults`）：[PASS / FAIL]
- 仓库规范（`check_git_contents.py --all-history`）：[PASS / FAIL]

## 5. 观察与剩余主要瓶颈（供下一步决策）
- **已明确解决的问题**：[1-2 句]
- **当前剩余 Top-2 耗时/CPU/内存瓶颈**：[结合上面实测数据，直接列出当前最值得继续打的 1-2 个点]
- **遇到的问题或妥协**：[如有任何异常、回退或折中，如实列出]
```
