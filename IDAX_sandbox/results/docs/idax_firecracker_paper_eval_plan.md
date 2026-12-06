# IDAX / Firecracker 论文评估补跑计划（Paper Evaluation Plan）

本计划基于已完成并验证通过的 **Milestone 1.5（`IDAX_sandbox/`）** 制定，目标是**在不做笨重的 Milestone 2 生产外围改造的前提下，用最小、最集中的实验集补齐顶级系统会议论文（OSDI / SOSP / FAST / EuroSys / ATC）Evaluation 章节所需的全部核心数据与图表素材**。

请 Codex **按 E1 → E2 → E3 → E4 顺序连续执行**，全程保持统一公平对照条件，最终输出可直接用于论文制表与绘图的汇总 CSV、图表和完整评估报告。

---

## 1. 论文评估问题（EQ）与实验映射

| 论文核心问题 | 对应实验 | 回答什么审稿人关切 |
| :--- | :--- | :--- |
| **EQ1：跨仓库端到端收益是否稳定？** | **E1：三仓库主矩阵**（`Xarray`、`Sphinx`、`Prettier`） | 证明内存节省、快照加速、fork 就绪和 CPU 持平不仅限于 Xarray，在密集小文件与 JS/TS 生态同样成立 |
| **EQ2：高并发下内存密度如何扩展？** | **E2：并发扩展性**（`1 / 4 / 7` 沙箱） | 量化并发数增加时 PFN 并集、`cgroup memory.peak` 与单机沙箱密度提升倍数 |
| **EQ3：开启回收（`GC=on`）与多代演化是否稳定？** | **E3：多代演化与 `GC=on` 对照** | 堵住“关 GC 才快 / 多代会空间泄漏”的审稿质疑，给出 `GC=on` 的真实延迟代价与零积压证据 |
| **EQ4：每项核心机制各自贡献多少？** | **E4：轻量机制消融** + 汇总既有 M1/M1.5 与 Round 1–4 消融 | 量化 `zeroed` RAM 导出、增量共享、M1.5 恢复优化的独立收益 |

---

## 2. 统一公平对照条件（全实验严格对齐 M1.5）

所有对比实验（**`Firecracker + OverlayBD`** vs **`Firecracker + IDAX`**）必须保持完全一致的环境与配置：

- **硬件与宿主**：物理核 cpufreq 固定 `2 GHz`，`KSM=off`；每组开始前清空 L1 宿主机页缓存；
- **虚拟化与存储栈**：同一 `6.19.9` guest/host 内核、同一 Firecracker `1.15.1-patch-v1`（`pci=off` + virtio-MMIO）、同一 `tools 0.1.0-idax.5`、每沙箱 `2 vCPU / 2 GiB`；
- **关闭未适配外围项**：两侧均 `pool=off`、`DAMON=off`、压缩 `off`；正文 `O_DIRECT` + durable `FLUSH`（保持与 M1.5 相同的 FD 核验）；
- **IDAX 定版默认开关**：`handoff_source_only=true`、`handoff_lazy_windows=true`、`IDAX_VSOCK_RECONNECT=fast`、`IDAX_RESTORE_PREFAULT_BYTES=131072`；
- **采样与呈现**：串行、交替顺序（`R1: OBD→IDAX`，`R2: IDAX→OBD`，若时间允许 E1 主矩阵建议跑 **3 轮** 以提供中位数 + min/max 范围；否则至少 2 轮），**报告中必须同时列出全部原始轮次数值与中位数**；
- **验收原则**：直接字节比较终态补丁 + 退出码/pytest 一致性 + 销毁零残留；禁止引入 SHA256 / 产物哈希门禁。

---

## 3. 四组核心实验清单（E1 → E4）

### E1：三仓库端到端主矩阵（最优先，4 并发多分支）

选取仓库中已冻结的 **3 个不同读写特征的真实代码仓库轨迹**，跑完全一致的多分支流程（主干 + early/late 并发分支 + 中途 repository snapshot）：
1. **`Xarray #6992`**（科学计算 Python，已有 M1.5 两轮数据；若本轮跑 3 轮或统一口径可同批次复跑）；
2. **`Sphinx #7590`**（文档构建，密集小 Python 文件读负载）；
3. **`Prettier #6604` 或 `#14400`**（JS/TS 生态，使用仓库既有冻结轨迹）。

**每仓库统一采集指标**：
- **内存维度**：总物理 PFN 并集（采样最大值）、文件缓存 PFN 并集（采样最大值）、`cgroup memory.peak`、内存时间积分（`GiB·s`）；
- **生命周期维度**：冷启动 `start`、`snapshot` 总耗时（及 `pause` / 准备+交接 / `save` 拆解）、`early fork` / `late fork`（三子全部就绪耗时）；
- **执行效率维度**：工具累计墙钟时间（s）、工具 CPU（s）；
- **一致性核验**：全部分支最终补丁逐字节相等、命令退出码向量一致、销毁后进程/ublk/FD/cgroup 零残留。

---

### E2：并发扩展性实验（`1 → 4 → 7` 沙箱，以 `Xarray #6992` 为代表）

在相同 L1 宿主机上，分别在并发度 **`1`、`4`、`7`** 沙箱下对比 `Firecracker + OverlayBD` 与 `Firecracker + IDAX`（注：若 `7` 沙箱在当前 L1 内存下触发 OverlayBD 内存压力，明确记录内存规格或在允许范围内测 `1 / 2 / 4 / 7`，如实呈现 OverlayBD 先触顶而 IDAX 仍稳定运行的单机密度优势）：
- 采集各并发度下的：总物理 PFN 并集、文件缓存 PFN 并集、`cgroup memory.peak`、每增加 1 个并发沙箱的边际物理内存增量（`MiB / sandbox`）、`fork` 就绪时延与工具墙钟/CPU；
- 产出可直接绘制“并发度 vs 物理内存扩展曲线”的 CSV 数据。

---

### E3：多代增量演化与 `GC=on` 代价验证

为回应审稿人关于“多代分支空间增长与回收开销”的关切，在 `IDAX_sandbox/` 上运行一组多代分支场景（例如连续 **5–8 代** “写入新热点数据 → `snapshot` → `fork` → 删除旧分支”，每代新增 16–32 MiB 覆盖/新文件），分别对比 **`GC=off`** 与 **`GC=on`**：
- 量化 `GC=on` 对单次 `snapshot` 耗时的真实增量（ms）；
- 记录每代结束后的宿主机磁盘占用、驻留 PFN、以及删除旧分支后空间/缓存是否稳定收敛（验证最终 GC 积压 = `0`、退出残留 = `0`）；
- 验证第 1 代与最后一代派生子沙箱均保持新增文件页的完整宿主 PFN 共享。

---

### E4：Firecracker 侧关键机制消融（仅补跑 2 组轻量 A/B）

M1 → M1.5 的 `VSOCK fast reconnect` 与 `16 MiB → 128 KiB` 预填预算消融、以及 Round 1–4 的底层机制消融（`ext4+radix` 查询非瓶颈、`handoff_lazy_windows` vs 全局按需、`Single-Flight`）已有完整数据，**无需重复跑**。本轮只补跑 Firecracker 侧缺失的 **2 组轻量 A/B**（在 `Xarray #6992` 上各跑 1–2 轮即可）：

1. **消融 A：显式 `zeroed` 增量 RAM 导出的独立贡献**
   - 对比 `zeroed=on`（默认） vs `zeroed=off`（关闭零覆盖优化，按普通 RAM 导出）；
   - 量化：`snapshot save` 耗时变化、RAM 快照增量文件体积（MiB）变化、子分支 `fork` 恢复内存与 PFN 差异。
2. **消融 B：仅基础镜像共享 vs 完整增量共享**
   - 对比“跳过交接（仅基础层 DAX 共享，新写入留普通层）” vs “完整 IDAX 增量共享”；
   - 量化：中途新写入文件在子分支中的文件缓存 PFN 节省量与 `snapshot` / `fork` 时延权衡。

---

## 4. 论文级交付产物与报告模板

实验原始大日志保留在本地忽略目录（不入 Git），在 `IDAX_sandbox/results/paper-eval/` 下输出以下轻量可入库/可画图产物（均 `< 1 MiB`）：
- `paper_eval_summary.csv`：包含 E1–E4 全部轮次原始数据的扁平表格，方便直接生成论文图表；
- `paper_eval_report.md`：按下方模板汇总全部实测结论，确保通过 `check_git_contents.py --all-history`。

```markdown
# IDAX / Firecracker 论文评估完整报告（Paper Evaluation）

## 1. 实验环境与公平对照核验
- 硬件 / 固定频率 / L1 宿主机配置 / 沙箱规格 / 内核与 Firecracker 提交
- 统一控制变量确认：pool=off | DAMON=off | KSM=off | kernel=6.19.9 | O_DIRECT + durable FLUSH

## 2. E1：三仓库端到端主结果（Xarray / Sphinx / Prettier，列全量原始轮次与中位数）
| 仓库 | 指标 | FC + OverlayBD (原始轮次 / 中位数) | FC + IDAX (原始轮次 / 中位数) | 变化 |
| :--- | :--- | :---: | :---: | :---: |
| Xarray #6992 | 物理 PFN 并集最大值 (MiB) / 文件缓存 (MiB) / cgroup peak (MiB) | | | |
| Xarray #6992 | snapshot (ms) / save (ms) / early fork (ms) / late fork (ms) | | | |
| Xarray #6992 | Tool time (s) / Tool CPU (s) | | | |
| Sphinx #7590 | 物理 PFN 并集最大值 (MiB) / 文件缓存 (MiB) / cgroup peak (MiB) | | | |
| Sphinx #7590 | snapshot (ms) / save (ms) / early fork (ms) / late fork (ms) | | | |
| Sphinx #7590 | Tool time (s) / Tool CPU (s) | | | |
| Prettier | 物理 PFN 并集最大值 (MiB) / 文件缓存 (MiB) / cgroup peak (MiB) | | | |
| Prettier | snapshot (ms) / save (ms) / early fork (ms) / late fork (ms) | | | |
| Prettier | Tool time (s) / Tool CPU (s) | | | |

## 3. E2：并发扩展性结果（1 / 4 / 7 沙箱，Xarray #6992）
| 并发沙箱数 | OBD PFN (MiB) | IDAX PFN (MiB) | 节省比例 | OBD cgroup peak (MiB) | IDAX cgroup peak (MiB) | 边际内存 (MiB/VM) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 | | | | | | |
| 4 | | | | | | |
| 7 | | | | | | |

## 4. E3：多代演化与 `GC=on` 验证
- 代数与每代写入量：___
- `GC=off` vs `GC=on` 的 `snapshot` 耗时对比：___ ms → ___ ms
- 磁盘占用与驻留 PFN 趋势、最终 GC 积压与退出残留：___

## 5. E4：关键机制消融汇总（可直接对应论文 Ablation 图表）
- **消融 A（`zeroed` RAM 导出 on vs off）**：save 耗时 / RAM 快照体积 / PFN 变化
- **消融 B（仅基础共享 vs 完整增量共享）**：文件缓存 PFN / 子分支首访 / snapshot 代价
- **既有消融索引（直接引用 M1.5 与 Round 1–4 实测数据）**：
  1. `VSOCK fast reconnect` + `128 KiB` 恢复预填（M1.5）：early/late fork `-50.2% / -76.6%`
  2. `handoff_source_only` + `handoff_lazy_windows`（R2/R3）：交接 `-76%`
  3. 旁路缓存消融（R1）：砍掉 80–95% `ext4+radix` 查询端到端 CPU 不变
  4. Single-Flight 消融（R4）：Host `__filemap_add_folio` 锁争用 `-99%`

## 6. 一致性、清理与论文 Limitations 透明边界
- 全部仓库终态补丁字节一致 / 退出码一致 / 销毁零残留 / `check_git_contents.py`：[PASS / FAIL]
- 如实列出实验边界（如单机原型、未启 pool/DAMON、样本轮次等）供论文 Evaluation/Limitations 直接引用
```
