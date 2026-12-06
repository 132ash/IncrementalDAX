# IncrementalDAX Round 3 根因排查与优化反馈报告

本轮依据 [Round 3 计划](idax_round3_window_and_pf_plan.md)，继续排查 Round 2 剩余的窗口请求、来源缺页和 Host 锁争用。生产改动限定为 **checkpoint 交接时暂缓紧凑窗口 EPT 预填**；运行时继续同步预填。全局按需建 EPT 的候选因冷 mmap 回退被收窄，提前填充来源 PTE 的另一候选因工具 CPU 回退被移除。

正式两轮结果：Xarray/BPO 的 handover **98.083→26.394 ms（−73.09%）**，完整 checkpoint **139.806→102.853 ms（−26.43%）**；save **839.286→803.845 ms**。GRPO 工具 CPU 差额仍存在，本轮没有解决它。本文中的 `previous` 指 Round 2 行为，历史结果目录中的 `final` / `native` 有时指已否决的全局按需候选，不能据目录名称将其当成最终版本；最终接受的实现快照名为 `scoped`。

## 1. Phase 1：先确认实际成本

### 1.1 Xarray/BPO：主要是同步 EPT 预填

统一为 `CLOCK_MONOTONIC` 后的独立基线剖面，在 early / late 两次交接中分别记录 49 / 28 次窗口请求。以下是 77 次合计；诊断包含 trace 开销，不能替代正式 Canary 中位数。

| 测量项 | 合计 ms | 次均 µs | 含义 |
| --- | ---: | ---: | --- |
| guest `window_request` | 52.285 | 679.03 | guest 函数入口到返回 |
| exit 到 QEMU 处理入口 | 0.361 | 4.68 | 同一 vCPU 的相关 MMIO exit 到 `window_command`，包含转交/BQL 等待 |
| QEMU `window_command` | 50.362 | 654.05 | 绑定检查、映射、来源准备、KVM 调用及返回状态 |
| 其中同步 `window_prefault` | 49.393 | 641.46 | QEMU 内的子阶段 |
| 其中来源预读提交 | 0.130 | 1.68 | `MADV_WILLNEED` 提交，并非完整磁盘服务时间 |
| QEMU 扣除上述两项的余量 | 0.839 | 10.90 | 映射、检查及其他管理开销 |
| 窗口线程内 KVM notifier zap | 0.091 | 1.19 | 与前述 QEMU 时间重叠，不能另行相加 |

early / late 的 guest 请求 p50 为 101.34 / 47.33 µs，p95 为 7,457.41 / 479.96 µs。同步预填约占 QEMU 窗口时间的 98.1%，有长尾；排队和窗口替换失效均不是主要项。这不支持为本轮引入批量 MMIO 协议，亦不支持改写 zap 范围。

预填内部墙钟为 49.076 ms，执行线程 user+sys 为 6.938 ms，差额 42.138 ms。记录到 18 次 major fault，但当前线程 `inblock=0`。**这证明存在同步 fault/等待成本，不能将差额全部称为磁盘 I/O**：已提交预读、其他线程执行、阻塞与调度均可能参与。本轮未把它伪装成精确的 `source_io_or_wait_ms` 磁盘分账。guest 总时间减 QEMU 总时间的 1.923 ms 也包含进出处理路径和诊断开销，不能全部叫 BQL 排队。

测量修正：早期 perf 默认时钟与 QEMU 的单调时钟存在约 1.1 ms 偏移，直接相减会制造错误的排队时间。新增 `perf record --clockid mono`，用 `verified-baseline-bpo` 与最终交接诊断验证。早期 GRPO trace 只用于计数、调用栈及稳定来源坐标分析，不引用跨时钟排队数值。最初 tracefs 追加写触发 seek 错误的失败运行保留在本地，改为 `os.open` / `os.write` 后重跑，未混入有效样本。

### 1.2 GRPO：请求多，但没有观察到大量窗口淘汰重映射

表中为两条轨迹各一次独立诊断、7 VM 合计，范围从首个工具开始到最后工具结束，历史映射状态从 VM 启动阶段建立。

| Round 2 行为 | Sphinx/GRPO | Xarray/GRPO |
| --- | ---: | ---: |
| 短读来源 `PREPARE` 请求 | 7,316 | 15,471 |
| 紧凑窗口 `MAP` 请求 | 1,497 | 6,272 |
| 其中 4 KiB MAP | 136 | 323 |
| `UNMAP` 请求 | 0 | 11 |
| 同一完整来源跨度重复 MAP | 0 | 0 |
| 分配地址低于历史高水位 | 7 | 26 |
| MAP 的 QEMU 总耗时 ms | 519.188 | 1,868.418 |
| 其中同步 EPT 预填 ms | 483.463 | 1,696.469 |
| PREPARE 的 QEMU 总耗时 ms | 72.933 | 145.696 |
| PREPARE 次均 µs | 9.969 | 9.417 |

地址低于高水位只说明复用了空洞，不能等同于热来源被淘汰。完整来源跨度重复 MAP 为零、UNMAP 很少；没有证据将 10k–26k 次 MMIO 归因于 thrashing。每次 MAP/PREPARE 仍走原协议，最终优化也不减少 GRPO 的请求次数。

最终版用统一时钟补齐 GRPO 的入口测量，MAP/PREPARE 次数与上表完全相同。Sphinx / Xarray 的 MAP 入口等待次均为 9.64 / 8.69 µs，PREPARE 为 13.11 / 12.98 µs；MAP 的 QEMU 总时间为 535.371 / 1,824.192 ms，其中同步预填占 499.491 / 1,687.702 ms。运行时仍以预填为主；这些 GRPO 数值是 exit→入口及 QEMU 内部测量，不冒充逐请求完整 guest 墙钟分布。

### 1.3 `pf_fixed`：绝大多数在原来源坐标，邻页映射已经起作用

分类依据 QEMU 来源/别名记录、`kvm_mmu_page_fault` 返回值及实际 present EPT 叶项变化；`pf_fixed` 不是全部 EPT violation。新建立页数按叶项实际覆盖折算，2 MiB 叶项计为 512 个 4 KiB 页。`spte_requested` 的目标级别与预填 ioctl 的进度均不能冒充新建 EPT 页数。

| Round 2 行为、工具区间 | Sphinx/GRPO | Xarray/GRPO |
| --- | ---: | ---: |
| 原来源坐标 `pf_fixed` | 19,549 | 79,150 |
| 其中已见同一来源页 / 同一 GPA | 24 / 24 | 64 / 64 |
| 原来源新建 EPT 页 / `pf_fixed` | 7.711 | 6.176 |
| 紧凑窗口 `pf_fixed` | 136 | 323 |
| 紧凑窗口已见同一 GPA | 0 | 0 |
| 紧凑窗口新建 EPT 页 / `pf_fixed` | 1.000 | 1.000 |
| RAM 或其他坐标 `pf_fixed` | 573 | 1,696 |

原来源占分类缺页约 96.5% / 97.5%；已见来源页只占原来源缺页的 0.123% / 0.081%。这是每 VM EPT 的首次触达，不代表 7 个 VM 都在重复从磁盘读取；物理来源页仍可共享。紧凑窗口残余的 4 KiB fault 只有 136 / 323 次，不能解释来源路径的大头。

原坐标同时服务短期 read 和大文件 mmap，仅凭 GPA 无法逐次精确分开这两类 syscall。因此本表诚实标为“原来源”，请求层面的 PREPARE/MAP 则可精确分开。已见来源页也不能自动归为 eviction：同一文件页通过另一别名访问会重复 source key，却不重复 GPA。记录没有支持大规模 zap 后反复缺页；此结论来自重复坐标、MAP/UNMAP 与调用栈的共同证据，不把单个零计数当作完整失效证明。

### 1.4 Host 锁：主要争用在 `filemap` 的 folio 加入路径

以下为叶函数 `queued_spin_lock_slowpath` 样本中的占比，按采样 period 加权；不是全部 Host CPU 占比。完整栈保存在各 `window-summary.json` 的 `locks.top_stacks`。

| 精确栈路径，叶函数向调用方 | Sphinx 锁样本占比 | Xarray 锁样本占比 |
| --- | ---: | ---: |
| `queued_spin_lock_slowpath → __filemap_add_folio → filemap_add_folio → page_cache_ra_unbounded → filemap_fault → __do_fault → __handle_mm_fault → handle_mm_fault → __get_user_pages → get_user_pages_unlocked → hva_to_pfn → __kvm_faultin_pfn → kvm_mmu_faultin_pfn → kvm_tdp_page_fault → kvm_mmu_do_page_fault → kvm_mmu_page_fault → vmx_handle_exit → kvm_arch_vcpu_ioctl_run` | 64.958% | 80.683% |
| `queued_spin_lock_slowpath → __task_rq_lock → try_to_wake_up → complete → blk_update_request → ublk_ch_uring_cmd_local → io_uring_cmd → __io_issue_sqe → io_issue_sqe → io_submit_sqes → __do_sys_io_uring_enter` | 22.503% | 6.585% |
| `queued_spin_lock_slowpath → _raw_spin_lock_irqsave → hrtimer_try_to_cancel.part.0 → hrtimer_cancel → schedule_hrtimeout_range_clock → poll_schedule_timeout.constprop.0 → do_sys_poll → __x64_sys_ppoll` | 4.446%，第 3 | 3.202%，第 4 |
| `queued_spin_lock_slowpath → _raw_spin_lock_irqsave → p9_virtio_zc_request → p9_client_zc_rpc.constprop.0 → p9_client_read_once → p9_client_read → v9fs_issue_read → netfs_unbuffered_read_iter_locked → netfs_unbuffered_read_iter → vfs_read → __x64_sys_pread64` | 非 Top-3 | 4.439%，第 3 |

主要增量是来源 filemap fault 引起的 page-cache folio 加入争用；其次为 ublk 完成时的调度唤醒。没有证据把它归为 KVM `mmu_lock` 主导。当前路径已有邻页准备，直接增加一套“批量填 EPT”并不能保证解决 page-cache 首次加入争用。

## 2. Phase 2：保留与回退

### 2.1 接受：只在交接期间省去紧凑窗口同步预填

`NativeCatalog.handoff()` 在交接前通过 `x-idax-window-policy(eager=false)` 暂时关闭新窗口的同步预填，来源预读和并行 source-only 准备继续执行。交接的 source worker 完成后，在 `finally` 中恢复 QMP 返回的原策略；成功和异常路径均覆盖。计时包含两次策略切换。QMP 与窗口安装通过 BQL 串行访问该状态，不改变已有窗口内容和失效协议。

独立开关为 [`lightweight-features.json`](../../linux/qemu/lightweight-features.json) 的 `handoff_lazy_windows`，设为 `false` 可关闭本轮优化。`window_eager_prefault` 默认保持 `true`，用于保证运行时原有预填行为；全局设 `false` 仅保留为实验对照。Round 2 的 `handoff_source_only` 继续独立保留。

| 文件 | 本轮改动 |
| --- | --- |
| [`native_catalog.py`](../../linux/qemu/native_catalog.py) | 用 try/finally 限定交接策略作用期，异常也恢复 |
| [`idax.c`](../../linux/qemu/idax.c)、[`idax.json`](../../linux/qemu/idax.json) | 新增策略 QMP，返回原值；设备默认 eager；可选来源诊断日志 |
| [`native_window.inc`](../../linux/qemu/native_window.inc) | 保留校验、映射、引用和预读，仅按策略跳过窗口 EPT 预填；可选逐请求诊断 |
| [`native_e1.py`](../../performance/scripts/native_e1.py) | 支持全局 eager 属性的实验开关 |
| [`test_catalog_query.py`](../../performance/scripts/tests/test_catalog_query.py) | 交接成功/失败及原策略 true/false 的恢复测试 |
| [`cpu_profile.py`](../../benchmarks/support/cpu_profile.py)、[`window_profile.py`](../../benchmarks/support/window_profile.py)、[`window_profile_report.py`](../../performance/scripts/window_profile_report.py) | 独立诊断的 Host 栈、实际 EPT 叶项、缺页与窗口分类 |

未改变 guest/Host KVM 内核、guest ABI、窗口分配尺寸或来源权限。binding/generation/边界检查、引用寿命、MMU notifier、durable FLUSH/FUA、O_DIRECT、原位封层、启动零扫描及 restore 的完整准备仍走既有实现。没有通过延迟释放或扩大设备描述范围换取速度。

### 2.2 否决：全局按需 EPT

该候选初看能把 BPO handover 中位数从 98.083 降到 23.791 ms，但 K2 初轮冷 mmap 从 282.478 增至 349.461 ms。为判断这是否是偶然噪声，只补了两轮交替顺序对照：基线为 289.783 / 360.328 ms，候选为 1,418.902 / 355.776 ms；冷 read 中位数也由 318.509 增至 395.768 ms。没有删掉 1.4 s 样本，也没有继续反复补跑来寻找有利结果。

因此全局关闭被否决，改为交接局部策略。它不是“没有退化的最终优化”，其正式 Canary 数据只作为被否决候选的证据保留。

### 2.3 否决：提前填充来源 PTE

针对 filemap 首次来源 fault 的锁热点，做了一项有界实验：在既有短读准备路径、已验证且不超过 2 MiB 的只读范围上调用 `MADV_POPULATE_READ`，持有 binding 引用并在等待时释放 BQL，失败回退 `WILLNEED`。这是尝试把来源页准备提前，不声称实现了新的 KVM 批量持锁算法。

以全局按需候选为相同底座，两个 GRPO 各做一次串行 A/B，顺序反转：

| 场景 | 底座 Tool time s | 加提前填充 s | 底座 Tool CPU s | 加提前填充 s |
| --- | ---: | ---: | ---: | ---: |
| Sphinx/GRPO | 59.122 | 65.483 | 47.014 | 53.579 |
| Xarray/GRPO | 293.179 | 317.258 | 275.724 | 296.721 |

工具 CPU 分别增加约 14.0% / 7.6%，故停止该方案，代码和默认开关均已移除；补丁仅存于本地 `rejected-read-populate.patch`。没有叠加更多提前准备策略，也没有因一次失败宣称所有内核批量取页方案都不可行。

## 3. 最终正式性能

BPO 的 checkpoint / handover / save 为两次切点之和；restore 为六个子分支 ready 时间均值后再取两轮中位数。Tool time / CPU 为轨迹中工具调用之和，PFN 为展开后的物理页并集。最后两列使用最终组同期 OverlayBD。独立剖面不混入正常中位数。

| 场景 | 指标 | Round 2 | 最终版 | 变化 | 同期 OverlayBD | IDAX / OverlayBD |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| xarray/BPO | checkpoint ms | 139.806 | 102.853 | -26.43% | 35.331 | 2.911× |
| xarray/BPO | handover ms | 98.083 | 26.394 | -73.09% | — | — |
| xarray/BPO | save ms | 839.286 | 803.845 | -4.22% | 874.568 | 0.919× |
| xarray/BPO | 平均 restore ms | 395.235 | 389.661 | -1.41% | 535.205 | 0.728× |
| xarray/BPO | Tool time s | 142.184 | 143.581 | +0.98% | 143.098 | 1.003× |
| xarray/BPO | Tool CPU s | 139.674 | 141.037 | +0.98% | 137.240 | 1.028× |
| xarray/BPO | PFN 并集 MiB | 4,978.512 | 4,966.898 | -0.23% | 8,708.875 | 0.570× |
| xarray/GRPO | Tool time s | 289.679 | 292.224 | +0.88% | 312.806 | 0.934× |
| xarray/GRPO | Tool CPU s | 273.004 | 275.101 | +0.77% | 256.256 | 1.074× |
| xarray/GRPO | PFN 并集 MiB | 4,978.324 | 4,979.568 | +0.02% | 7,488.008 | 0.665× |
| sphinx/GRPO | Tool time s | 58.662 | 58.818 | +0.27% | 66.161 | 0.889× |
| sphinx/GRPO | Tool CPU s | 46.952 | 46.937 | -0.03% | 40.602 | 1.156× |
| sphinx/GRPO | PFN 并集 MiB | 3,063.686 | 3,066.018 | +0.08% | 3,916.359 | 0.783× |

交接两轮分别为基线 97.385 / 98.781 ms、最终版 25.419 / 27.370 ms；最终完整 checkpoint 为 103.487 / 102.219 ms。收益在两轮均存在，且有同步预填被省去的机制证据。约 1% 的工具时间变化不作为继续调参的依据。

**交接节省不能全部算作完整 checkpoint 收益。** 内部 `pause_ns` 中位数为 135.722→67.975 ms，durable 为 27.466→31.944 ms；后续 block GC 为 2.768→33.762 ms，主要增量在 early 切点。该阶段包含可达性检查、unlink 和目录 fsync，现有计时不能再精确区分它们。完整 `checkpoint_ns` 仍把这段算在内，因此净改善是 36.953 ms，而非 handover 的 71.688 ms。没有删除 fsync、移动计时边界或把延后的成本藏到验收之外。

独立交接剖面的最终对照如下。两次运行来源请求总量均为 **94,134,272 B**，实际驻留范围的窗口分段数不同，故同时列次数和次均，不假定每一段一一对应。

| BPO 诊断项 | Round 2 行为 | 最终版 |
| --- | ---: | ---: |
| 交接窗口请求次数 | 77 | 93 |
| guest `window_request` 合计 ms | 52.285 | 2.944 |
| guest 次均 µs | 679.03 | 31.66 |
| QEMU 窗口合计 ms | 50.362 | 1.000 |
| 同步窗口 EPT 预填 ms | 49.393 | 0.000 |
| 来源预读提交 ms | 0.130 | 0.131 |
| exit 到 QEMU 入口 ms | 0.361 | 0.333 |
| 窗口线程 notifier zap ms | 0.091 | 0.104 |
| 诊断中的 handover ms | 89.214 | 41.616 |

最终 early / late 请求 p95 为 47.11 / 71.05 µs。交接外仍有 1,481 次 MAP 执行同步预填；父 VM 在最后一次保存之后的新 MAP 也记录到非零预填，确认策略恢复生效。该表证明省去的是交接预填，不是减少 MMIO 次数或删除来源准备；trace 中的 handover 与正式两轮的 26.394 ms 分开呈现。

## 4. 关键机制指标与剩余瓶颈

最终实现另行完成两个 GRPO 的独立诊断，数据如下。锁占比为 Host `cycles:H` 的叶函数采样占比，增量 pp 各自减去同期 OverlayBD。

| 指标 | Sphinx 基线 → 最终版 | Xarray 基线 → 最终版 |
| --- | ---: | ---: |
| Host `pf_fixed` 增量 | 20,272 → 20,271 | 81,183 → 81,198 |
| `mmio_exits` | 10,011 → 10,013 | 26,343 → 26,328 |
| `tlb_flush` | 835 → 747 | 6,485 → 17,245 |
| Host 锁叶函数采样占比 | 1.893% → 1.673% | 1.863% → 2.072% |
| 相对同期 OverlayBD 的锁增量 pp | +1.604 → +0.981 | +1.503 → +1.745 |
| 原来源 `pf_fixed` | 19,549 → 19,549 | 79,150 → 79,138 |
| 原来源新建页 / `pf_fixed` | 7.711 → 7.711 | 6.176 → 5.958 |
| 紧凑窗口 `pf_fixed` | 136 → 136 | 323 → 323 |

最终组 OverlayBD 的 `pf_fixed / mmio_exits / tlb_flush` 为 Sphinx `862 / 318 / 2`、Xarray `2,937 / 467 / 98`；锁占比为 0.693% / 0.328%。最终 trace 无记录丢失，所有 kprobe miss 为 0。原来源重复页为 24 / 23，紧凑窗口重复 GPA 仍为 0，主要 filemap 栈没有消失。

**本轮未实现 GRPO 缺页、MMIO 或锁争用削减。** Sphinx 的采样占比下降不归功于交接优化，因为 GRPO 不进入该交接路径；Xarray 的 TLB 计数反而增加，原值保留。`tlb_flush` 包含 vCPU 本地/当前上下文等多种刷新，不能等同于窗口替换的 remote zap 次数；现有 trace 未对这 17,245 次逐次分账，不能声称已解释其增量。正常两轮 CPU/Tool time 未见相应明显回退，单次受扰动的诊断计数不作为继续改写窗口策略的依据。

以下是**已否决的全局按需候选**，单列以说明为何不能只看单个机制计数选择方案：

| 指标 | Sphinx 基线 → 全局按需 | Xarray 基线 → 全局按需 |
| --- | ---: | ---: |
| Host `pf_fixed` 增量 | 20,272 → 22,303 | 81,183 → 89,765 |
| `mmio_exits` | 10,011 → 10,015 | 26,343 → 26,320 |
| `tlb_flush` | 835 → 776 | 6,485 → 391 |
| Host 锁叶函数采样占比 | 1.893% → 2.108% | 1.863% → 1.845% |
| 相对同期 OverlayBD 的锁增量 pp | +1.604 → +1.819 | +1.503 → +1.485 |
| 紧凑窗口 `pf_fixed` | 136 → 2,166 | 323 → 8,892 |

这说明取消预填会把紧凑窗口工作移到真正访问时，`pf_fixed` 甚至增加。Xarray 的 TLB 计数下降未带来可靠的冷访问收益，不能单凭一个计数选择方案。全局按需下紧凑窗口已见来源页为 576 / 1,812 次，但重复 GPA 都为 0，属于同一来源经不同映射触达，不可描述为窗口反复淘汰。

最终版只在 BPO 交接启用新策略，GRPO 的来源缺页和窗口预填路径恢复基线行为，不把候选的 TLB 下降作为最终收益。计数工具区间与 Host debugfs 采样边界略有不同，分类表与 debugfs 总量不强求逐项相等。

## 5. 正确性与微基准

| 验证 | 结果 |
| --- | --- |
| `/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v` | PASS，141 项，含本轮交接策略恢复 |
| `/usr/bin/python3 -m unittest discover -s tests/unit -v` | PASS，68 项 |
| `python3 performance/scripts/lightweight_hints_test.py` | PASS，ASAN/UBSAN；范围、代际、淘汰、重放、分配失败、所有权及并发回收 |
| `cargo test --features ublk --bin idax-overlaybd` | PASS，29 项，含 FUA 与 checkpoint 恢复 |
| 最终版 KASAN：`smoke startup-lifecycle branch checkpoint-faults` | PASS，四阶段 exit=0，host kernel diagnostics 为空 |
| `python3 scripts/check_git_contents.py --all-history` | PASS，54 commits / 2,005 blobs / 0 violations |

Python 使用系统解释器，避免本机 Conda Python 缺少 `os.memfd_create` 的环境差异。KASAN 在全局候选阶段已做过一次；收窄实现并新增 QMP 生命周期后，对最终版本重新完整执行一次，未沿用旧候选结果。

复用既有 audit 检查基线与最终版的 **24 个正式样本**：冷缓存边界、2 vCPU / 3 GiB、O_DIRECT、恢复范围、来源 PFN 共享、无超时/OOM/压力事件以及 FD/cgroup/runtime 回收均通过。跨系统、轮次及实现的 **168 组终态文件逐字节一致**，输入命令一致；没有新增哈希门禁。

相对固定参考样本的 64 处退出码差异全部为既有 `pipefail + head` 的 `0↔141` SIGPIPE；其中 6 处 stdout 差异均在 Sphinx `early_2_inspect/004` 的只读检查，因前段 grep/head 的退出码影响后续 `&&` 分支。没有宣称 stdout 和退出码逐项相同，也未修改轨迹掩盖这些差异。被否决的来源 PTE 候选另有 28 组终态文件一致性检查通过。

### 5.1 K2：关闭全局按需，消除冷 mmap 回退

最终基线/优化两轮串行、交替顺序，在相同阶段配对比较；每组 7 VM。以下为两轮中位数。

| K2 指标 | Round 2 | 最终版 |
| --- | ---: | ---: |
| read 冷扫描 ms | 389.248 | 397.366 |
| read 热读 5 遍 ms | 86.737 | 84.691 |
| read 撤映射后重读 ms | 112.973 | 112.256 |
| mmap 冷扫描 ms | 356.873 | 354.965 |
| mmap 热读 5 遍 ms | 19.663 | 18.787 |
| mmap 关闭重开 ms | 27.182 | 25.850 |
| mmap 撤映射后重读 ms | 635.681 | 634.945 |
| mmap 冷扫描 Host CPU s | 1.114 | 1.140 |
| read PFN 并集 MiB | 2,085.309 | 2,086.047 |
| mmap PFN 并集 MiB | 2,078.947 | 2,081.045 |
| mmap 设备描述元数据 MiB/VM | 0.500 | 0.500 |

最终版冷 mmap 两轮为 359.020 / 350.910 ms，基线为 352.854 / 360.893 ms；没有延续全局候选的回退。read 为零设备描述元数据，mmap 每个 VM 都为 0.5 MiB；两实现的 mmap 预填均为 768 次/VM，fallback 为零，结束后注册页归零。read 冷扫描约 8 ms、Host CPU 约 0.026 s 的小差值不作为收益或进一步调参的理由。

### 5.2 K1 / K3

各一次正式运行，用于内容、机制及明显退化检查；checkpoint 使用内部 `pause_ns`，不与第 3 节包含后续 GC 的控制器边界混用。

| K1 history | pending | 基线 checkpoint ms | 最终版 ms | 基线 handover ms | 最终版 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| 1,000 | 100 | 67.002 | 68.683 | 8.087 | 8.437 |
| 10,000 | 100 | 51.648 | 53.183 | 5.851 | 6.596 |
| 10,000 | 1,000 | 175.970 | 185.676 | 16.261 | 17.055 |

| K3 指标 | 基线 | 最终版 |
| --- | ---: | ---: |
| 连续代数 | 32 | 32 |
| checkpoint 均值 ms | 25.738 | 27.032 |
| checkpoint 中位数 ms | 23.047 | 23.669 |
| durable 均值 ms | 16.900 | 18.005 |
| 第一代 handover ms | 40.769 | 43.024 |
| 增量共享 PFN MiB | 1,268.699 | 1,269.328 |
| 保留版本 PFN MiB | 1,269.980 | 1,272.598 |
| stop 后注册页 | 0 | 0 |

K1 逐字节验证 checkpoint 后的 pending 内容，K3 完成 32 代、旧版本重放和来源 PFN 一致性，回收后注册页归零。保留版本仍存活时的注册页不被误判为泄漏。

这里没有微基准加速：作用域切换增加两次 QMP 往返，K1 小型交接实测多 0.35–0.79 ms。pending=1,000 的 checkpoint 多 9.706 ms，其中未改动的 durable 多 9.349 ms；K3 checkpoint 均值多 1.294 ms，其中 durable 多 1.104 ms。保留这项明确而有界的控制成本，以避免全局按需造成冷访问回退；没有围绕亚毫秒差异或单轮同步波动再迭代。

## 6. 实验边界、复现与证据

基线为本轮开始时的 Round 2 工作区快照 `build/idax-round3/baseline`，保留用户既有未提交改动；没有重置工作区、重写历史或把上轮未提交内容冒充本轮改动。最终实现为 `build/idax-round3/scoped`。快照按流式逐字节比较固定，没有 SHA256/哈希门禁。

正式实验串行、两轮中位数、OverlayBD→IDAX / IDAX→OverlayBD 交替顺序；固定 24 个物理 CPU / 2.8 GHz，实验 Host 24 vCPU / 24 GiB，每个 sandbox 2 vCPU / 3,072 MiB，7 分支。保持 min-native-bytes=0、order9、adaptive source、64 KiB density hint、trained descriptors、prepared-binary、envelope bindings、prepare-mode=off、自动 pipeline/retirement、restore reuse 和 RAM writeback。

```bash
source env.sh
python3 performance/scripts/core_agent_suite.py \
  --output results/idax-round3/scoped-xarray \
  --implementation build/idax-round3/scoped \
  --counts 7 --tasks xarray-6992 --strategies bpo grpo --pairs 2
python3 performance/scripts/core_agent_suite.py \
  --output results/idax-round3/scoped-sphinx \
  --implementation build/idax-round3/scoped \
  --counts 7 --tasks sphinx-7590 --strategies grpo --pairs 2
```

诊断开关说明见 [`performance/scripts/README.md`](../../performance/scripts/README.md)。仅独立诊断启用 `--cpu-profile` / `--checkpoint-diagnostic` 和 `prefault_profile=true`；normal 不安装 kprobe，不输出逐窗口日志。Trace 在独占的实验 Host 内创建并回收，记录丢失与 probe miss 信息保留。

原始证据按仓库规范留在本地 [`results/idax-round3`](../../results/idax-round3/)：

- `verified-baseline-bpo/`、`scoped-profile-bpo/`：统一时钟后的交接对照；`checkpoint-summary.json` 为细分汇总。
- `profile-{sphinx,xarray,bpo}/`：第一阶段剖面；`final-profile-{sphinx,xarray}/`：实际 EPT 叶项补充证据，包含 eager / 全局按需 / OverlayBD。
- `scoped-profile-{sphinx,xarray}/`：最终实现的独立 GRPO 剖面，统一时钟，并含同期 OverlayBD；各目录的 `window-summary.json` 保存分类、分布和调用栈。
- `baseline-{xarray,sphinx,micro}/`、`scoped-{xarray,sphinx,micro}/`、`scoped-k2/`：最终正式对照与微基准。
- `candidate-{sphinx,xarray}/`、`final-{xarray,sphinx,micro}/`、`k2-check/`：被否决候选及回退依据，未删除不利样本。
- `scoped-kasan/`、`scoped-test-*.log`、`test-{hints,rust}.log`、`test-git-history.json`：验证记录；早期全局候选的 KASAN 单独保留。
- `run-phase1.sh`、`run-candidates.sh`、`run-final.sh`、`run-scoped.sh`：执行命令与顺序；各 suite、CPU 记录和 cleanup JSON 保存配置及回收结果。

仓库检查规则只为 `improvement/round3/` 的直接子层 Markdown 增加与 `IDAX-next` 相同的文档例外，并同步仓库规范；原始结果、构建产物和 1 MiB 上限规则未放宽。

## 7. 收口结论

接受交接局部的 `handoff_lazy_windows`：正常两轮验证了 **handover −73.09%、完整 checkpoint −26.43%、save −4.22%**；restore、Tool time、PFN 和设备描述元数据没有明显回退。K2 暴露的全局冷 mmap 风险已通过收窄作用域消除，单元测试、KASAN、故障注入、正式轨迹、K1/K2/K3 与清理检查均完成。被否决方案与不利数据完整保留，没有反复挑选有利样本。

剩余问题有明确边界：GRPO 的首次来源映射和 Host filemap folio 加入争用仍在，Xarray 的 TLB flush 分账尚未闭合；缩短交接后，完整 checkpoint 中的 block GC/目录同步成本更显著。若另开一轮，应先细分这些路径，再决定是否改来源页准备或 GC 时机；现有证据不支持直接去掉持久化同步、扩大窗口、改写 MMU 锁或延迟释放。

本轮按两条优化线各验证一个主要方向，否决退化后收窄最终实现，完成必要复核后停止。小型交接额外控制成本和约 1% 的工具时间差异如实记录，不再围绕它们继续调参。
