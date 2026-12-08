# IncrementalDAX Round 2 根因排查与优化反馈报告

执行日期：2026-12-04（Asia/Shanghai）。执行依据：[根因排查与定向优化计划](idax_root_cause_and_optimization_plan.md)。

本轮保留一项有独立开关的 checkpoint 优化：两轮中位数 handover 降低 10.42%、checkpoint 降低 5.09%，完整验证通过。收益有限，工具 CPU 开销尚未解决；优化后剖面显示剩余等待主要位于窗口准备，见第 5 节。

## 1. Phase 1 根因剖面结论

### 1.1 工具 CPU 增长归因

正常基线的 CPU 差额约有 **67% 来自 sys**。Guest 采样的首要增量是 `_copy_to_iter`，随后是 `copy_page`、`window_request`；没有证据支持重做 inode/gen 旁路表、窗口 setup 缓存或增加小文件 page cache。

测量分为三个独立用途：正常 Canary 用进程 rusage 评价性能；guest `cpu-clock` 199 Hz / host `cycles:H` 用来找函数热点；另一次 `perf stat` 采集硬件事件。多组 PMU 事件在嵌套虚拟化中带来显著扰动，例如 Sphinx 的 IDAX 工具 CPU 从正常约 46.7 s 增到 126.4 s，所以硬件事件轮次的 CPU/时延不参与收益计算。只采样的 Sphinx 工具 CPU 仍有约 5.7% 扰动，也只用来定位路径。

以下 Top-10 是各系统自身采样 period 归一化后的**独占占比差（百分点，pp）**，不是精确的额外 CPU 秒数，也不能将 guest 与 host 相加。采样覆盖 7 个 guest 控制进程及其工具后代、host VM/后端进程；全部报告的 lost samples 为 0。部分发行版 ELF 无完整符号，保留 `DSO+地址`，没有把未知地址强行归因给某个函数。Host 的 PMU 切换函数本身也会受到采样影响。

#### user / sys：无剖面基线两轮中位数，单位 s

| GRPO 7 | IDAX user | OverlayBD user | IDAX sys | OverlayBD sys | CPU 差额 | sys 占差额 |
| --- | --- | --- | --- | --- | --- | --- |
| sphinx | 38.409 | 36.480 | 8.291 | 4.306 | 5.914 | 67.4% |
| xarray | 246.607 | 240.427 | 28.042 | 15.253 | 18.969 | 67.4% |

#### KVM：仅函数采样轮次

| 任务 | 事件 | IDAX | OverlayBD | 比值 |
| --- | --- | --- | --- | --- |
| sphinx | exits | 467,896 | 470,214 | 1.00× |
| sphinx | pf_fixed | 20,336 | 861 | 23.62× |
| sphinx | mmio_exits | 10,009 | 318 | 31.47× |
| sphinx | hypercalls | 0 | 0 | — |
| sphinx | tlb_flush | 4,494 | 0 | — |
| xarray | exits | 1,465,343 | 1,456,399 | 1.01× |
| xarray | pf_fixed | 81,450 | 2,929 | 27.81× |
| xarray | mmio_exits | 26,325 | 468 | 56.25× |
| xarray | hypercalls | 0 | 0 | — |
| xarray | tlb_flush | 7,835 | 116 | 67.54× |

#### 硬件事件：另一次受 PMU 扰动的诊断，不参与正式性能计算

| 任务 | 事件 | IDAX | OverlayBD | 比值 |
| --- | --- | --- | --- | --- |
| sphinx | cycles | 107,544,277,115 | 106,559,755,607 | 1.009× |
| sphinx | instructions | 183,018,664,384 | 183,416,226,630 | 0.998× |
| sphinx | dTLB-load-misses | 42,853,649 | 36,720,988 | 1.167× |
| sphinx | iTLB-load-misses | 103,831,864 | 87,060,970 | 1.193× |
| sphinx | page-faults | 1,006,934 | 1,023,300 | 0.984× |
| xarray | cycles | 685,926,992,913 | 688,554,361,047 | 0.996× |
| xarray | instructions | 1,109,909,501,381 | 1,110,965,513,221 | 0.999× |
| xarray | dTLB-load-misses | 384,401,352 | 346,646,117 | 1.109× |
| xarray | iTLB-load-misses | 445,618,798 | 490,319,909 | 0.909× |
| xarray | page-faults | 4,871,798 | 4,882,219 | 0.998× |

#### sphinx / guest 增量 Top-10

| 序号 | 函数 / 路径 | IDAX | OverlayBD | 增量 pp |
| --- | --- | --- | --- | --- |
| 1 | `_copy_to_iter` | 5.902% | 0.245% | +5.657 |
| 2 | `window_request` | 1.746% | 0.000% | +1.746 |
| 3 | `copy_page` | 0.666% | 0.000% | +0.666 |
| 4 | `ld-linux-x86-64.so.2+0x0000000000013550` | 0.535% | 0.000% | +0.535 |
| 5 | `git+0x00000000001d9935` | 0.513% | 0.000% | +0.513 |
| 6 | `tupledealloc` | 0.982% | 0.810% | +0.172 |
| 7 | `lookdict_unicode` | 1.102% | 0.933% | +0.169 |
| 8 | `_raw_spin_lock` | 0.949% | 0.786% | +0.164 |
| 9 | `_PyFunction_Vectorcall` | 0.687% | 0.528% | +0.160 |
| 10 | `PyUnicode_Substring` | 0.175% | 0.025% | +0.150 |

#### sphinx / host 增量 Top-10

| 序号 | 函数 / 路径 | IDAX | OverlayBD | 增量 pp |
| --- | --- | --- | --- | --- |
| 1 | `queued_spin_lock_slowpath` | 1.115% | 0.548% | +0.568 |
| 2 | `__filemap_add_folio` | 0.550% | 0.000% | +0.550 |
| 3 | `vmx_vmexit` | 2.042% | 1.534% | +0.509 |
| 4 | `restore_fpregs_from_fpstate` | 0.759% | 0.327% | +0.431 |
| 5 | `libglib-2.0.so.0+0x000000000005e15e` | 1.380% | 0.979% | +0.401 |
| 6 | `idax_overlaybd::native::Target::handle_io_request::{closure}` | 0.329% | 0.000% | +0.329 |
| 7 | `xas_start` | 0.325% | 0.002% | +0.323 |
| 8 | `next_uptodate_folio` | 0.320% | 0.000% | +0.320 |
| 9 | `fput` | 3.322% | 3.028% | +0.294 |
| 10 | `kvm_arch_vcpu_ioctl_run` | 2.112% | 1.823% | +0.288 |

#### xarray / guest 增量 Top-10

| 序号 | 函数 / 路径 | IDAX | OverlayBD | 增量 pp |
| --- | --- | --- | --- | --- |
| 1 | `_copy_to_iter` | 2.396% | 0.222% | +2.174 |
| 2 | `copy_page` | 1.075% | 0.000% | +1.075 |
| 3 | `window_request` | 0.865% | 0.000% | +0.865 |
| 4 | `ld-linux-x86-64.so.2+0x0000000000013550` | 0.263% | 0.000% | +0.263 |
| 5 | `ld-linux-x86-64.so.2+0x0000000000009562` | 0.132% | 0.000% | +0.132 |
| 6 | `libc.so.6+0x00000000001b20bc` | 0.116% | 0.004% | +0.112 |
| 7 | `frame_dummy` | 0.107% | 0.000% | +0.107 |
| 8 | `frame_dealloc` | 0.959% | 0.882% | +0.078 |
| 9 | `llvm::StringMapImpl::LookupBucketFor(llvm::StringRef)` | 0.142% | 0.069% | +0.073 |
| 10 | `handle_softirqs` | 0.393% | 0.328% | +0.065 |

#### xarray / host 增量 Top-10

| 序号 | 函数 / 路径 | IDAX | OverlayBD | 增量 pp |
| --- | --- | --- | --- | --- |
| 1 | `queued_spin_lock_slowpath` | 2.199% | 0.268% | +1.931 |
| 2 | `add_atomic_switch_msr.constprop.0` | 8.961% | 8.137% | +0.824 |
| 3 | `clear_page_erms` | 2.714% | 2.090% | +0.623 |
| 4 | `vmx_vcpu_run` | 6.354% | 5.732% | +0.622 |
| 5 | `kvm_arch_vcpu_ioctl_run` | 3.232% | 2.704% | +0.528 |
| 6 | `xas_start` | 0.469% | 0.000% | +0.469 |
| 7 | `next_uptodate_folio` | 0.416% | 0.000% | +0.416 |
| 8 | `__filemap_add_folio` | 0.398% | 0.000% | +0.398 |
| 9 | `vmx_vmexit` | 3.732% | 3.347% | +0.385 |
| 10 | `std::thread::local::LocalKey<T>::with` | 0.424% | 0.080% | +0.345 |

`pf_fixed` 是本机可用的 KVM 缺页代理指标，debugfs 未提供单独的 `ept_violation`；不能将它等同于全部 EPT violation。IDAX 的 `pf_fixed` 增至约 24–28 倍、MMIO 增至约 31–56 倍，但 **总 exits 仅为 1.00–1.01 倍**。本机 `LLC-load-misses` 不受支持，原始 probe 错误已保留，未以 0 替代。dTLB miss 增加，但 iTLB miss 在 Xarray 反而下降，不能凭这些受扰动的数据认定紧凑 mmap 的布局是主要根因。

为区分 `_copy_to_iter` 的首次映射与稳定拷贝成本，额外对 Sphinx 的 64 个原有 Python 文件做了有界实验：总计 953,192 B（0.909 MiB），保持文件描述符打开，固定并预触达目标 buffer；字节比较在计时之外。IDAX 清除来源 EPT 映射但保留来源文件缓存，OverlayBD 作为热 page cache 对照。

| 读取阶段 | IDAX 时间 | OverlayBD 时间 | IDAX / OverlayBD pf_fixed |
| --- | --- | --- | --- |
| 首遍 64 次读取 | 1.921 ms | 0.195 ms | 48 / 0 |
| 后续 256 遍，16,384 次读取，232.713 MiB | 27.547 ms | 29.404 ms | 0 / 0 |
| 后续 256 遍 sys CPU | 12.787 ms | 10.542 ms | — |

热读的纯复制/系统调用成本没有出现接近整条轨迹的额外开销，首遍 EPT 缺页则有明显代价。因此证据更支持**首次来源映射、准备和缺页等待放大拷贝路径耗时**。这不是全轨迹逐次 EPT 归因，实验也未覆盖关闭后重开、跨工具生命周期或全部 Xarray 文件；不能声称每一个 `_copy_to_iter` 样本都是 EPT fault。当前证据不支持用新的 guest page cache 晋升机制处理该问题。

### 1.2 Checkpoint / Handover 内部拆解

用独立诊断轮次记录 host/guest 时间戳、现有 handoff 内核计数和有界 function_graph；没有给正常读写热路径增加计时。Xarray 为 BPO 两次 checkpoint 的合计，k1 为 history=10,000 / pending=1,000 的一次 checkpoint。占比以各自 checkpoint pause 为分母：143.594 ms / 248.795 ms。

| 子阶段 | Xarray/BPO ms / 占比 | k1 pending=1,000 ms / 占比 |
| --- | --- | --- |
| `cursor_scan_ms` | 6.123 / 4.3% | 6.287 / 2.5% |
| `pte_unmap_tlb_ms` | 0.051 / 0.04% | 0.078 / 0.03% |
| `folio_replace_ms` | 14.657 / 10.2% | 3.373 / 1.4% |
| 来源注册/准备（guest） | 76.761 / 53.5% | 1.234 / 0.5% |
| `ioctl_control_ms`（控制与批次余量） | 8.576 / 6.0% | 10.634 / 4.3% |
| `host_source_prep_ms`（与 guest 重叠） | 84.535 / 58.9% | 2.698 / 1.1% |
| 其中 host KVM EPT 预填 | 75.340 / 52.5% | 0.964 / 0.4% |
| `order9_reclaim_ms`（save 阶段，pause 之外） | 1.214 / 0.8% 等值 | 不调用 |
| `durable_seal_ms`（freeze + backend + 索引发布） | 36.900 / 25.7% | 226.477 / 91.0% |
| handover 合计 | 106.169 / 73.9% | 21.607 / 8.7% |

统计口径：`folio_replace` 为 install 内核总时间减来源注册和解除映射，包含 clean folio 移除、共享条目安装及该段管理开销；`ioctl_control` 为 handover 减 cursor 与 install 内核时间，包含 RPC、序列化、批次协调及 join 余量，不冒充纯 ioctl 指令成本。来源注册从 folio 替换中单列，避免把整个 100 ms 错归到 XArray。Host 准备是重叠阶段，表内不能直接求和；order9 在 save 中，也不能加回 pause；该项列 guest 执行时间，含控制往返为 1.655 ms。

进一步分解得到：

- Xarray early 的 `memremap_pages` 合计 60.935 ms，其中 RCU 等待约 60.7 ms；该次 guest 注册合计 63.354 ms。late 的来源获取约 13.382 ms，其中 `window_request` 约 13.096 ms。实际 host 预填已经在另一 vCPU 上与 guest 交接并行，但会占用同一个 mapping worker，使后来的窗口请求等待；不能把现有代码描述成完全串行。
- 两次 Xarray checkpoint 的 `lru_add_drain_all` 合计约 0.173 ms、解除映射约 0.051 ms；没有理由改造 LRU drain、批量 TLB 或 folio 延迟释放。`filemap_remove_folio` 合计约 5.390 ms，也不是最大的等待点。
- k1 pending=1,000 的 `sync_filesystem` 约 208.069 ms，`ext4_freeze` 约 6.215 ms；`blkdev_issue_flush` 总计仅 1.368 ms，backend seal 约 6.607 ms。**这只能证明冻结同步占大头，不能证明已到 FLUSH/FUA 的物理下限。** 保留全部持久化语义。

诊断 trace 会增加耗时，尤其 k1 的 `complete_ns` 包含 trace 回传，不能用于性能验收；正式 k1 结果见第 4 节。

## 2. Phase 2 方案与改动

### 2.1 工具 CPU：本轮不改架构

没有增加小文件晋升缓存。现有 KVM 来源缺页路径已经具备有界邻页预映射，不能把“增加一层批量预映射”当作尚未实现的新方案。若继续优化，需要先针对实际来源/alias 边界找到未被当前机制覆盖的缺页，而不是简单扩大范围。Host 锁采样也不足以支持某个锁的无锁化。因此本轮保留 CPU 路径，承认其开销尚未解决。

### 2.2 Checkpoint：仅准备共享来源，省去父 VM 的整段 EPT 预填

复用已有 `source_only` 协议，允许独立 checkpoint 在没有 restore-group 状态 FD 时调用它。`handoff_ranges` 继续并行预读和准备不可变来源，guest 即时完成 clean folio 交接；未预填的来源由父分支后续读取按需建立 EPT；既有窗口自身的准备流程继续执行。子分支 restore 仍执行完整范围验证和 EPT 准备。这样避免 mapping vCPU 长时间执行父分支的整段预填；不绕过 `memremap_pages` 的 RCU 安全条件。优化后窗口自身仍需完成准备，净收益和等待转移见第 5 节。

独立开关为 [`lightweight-features.json`](../../linux/qemu/lightweight-features.json) 的 `handoff_source_only`，设 `false` 可恢复原路径。启用需要重建 QEMU；未启用 sealed FD 的路径仍走原行为。

| 文件 | 改动目的 |
| --- | --- |
| [`native_catalog.py`](../../linux/qemu/native_catalog.py) | 交接按开关调用 source-only；保存每批控制时间与诊断信息 |
| [`native_memory.py`](../../linux/qemu/native_memory.py) | source-only 仍强制 sealed range FD，允许无 group FD |
| [`idax.c`](../../linux/qemu/idax.c)、[`idax.json`](../../linux/qemu/idax.json) | 允许独立来源准备；无 group 时同样执行预读；仅跳过 EPT population |
| [`checkpoint_wire_check.py`](../../performance/scripts/checkpoint_wire_check.py)、[`test_checkpoint_wire.py`](../../performance/scripts/tests/test_checkpoint_wire.py) | 非法载荷、代际、边界、FD 所有权；验证保留预读且 KVM 调用为 0 |
| [`cpu_profile.py`](../../benchmarks/support/cpu_profile.py)、[`read_reuse_probe.py`](../../benchmarks/support/read_reuse_probe.py)、性能脚本诊断入口 | 将采样、硬件事件、冷/热读证据与正式样本分开 |

完整批次仍在准备前校验 binding、generation、不可变性、长度和边界；绑定引用覆盖整个准备过程。没有改 FLUSH/FUA、O_DIRECT、guest cache 所有权、folio 即时释放、order9、窗口/mmap 布局或恢复准入条件。

## 3. 最终端到端性能：每场景两轮中位数

BPO 的 checkpoint、handover、save 为两次切点之和；checkpoint 使用控制器 `checkpoint_ns`，第 1.2 节细分使用内部 `pause_ns`，控制边界略有区别；restore 为每次运行六个子分支 ready 时间的均值，再取两轮中位数。Tool time 为原轨迹各工具调用墙钟时间之和，Tool CPU 为工具 user+sys 之和；PFN 为终态展开后的物理页并集。最后两列使用优化组同期的 OverlayBD 两轮中位数。OverlayBD 没有对应的共享来源 handover，故该比值记为“—”。

| 场景 | 指标 | 本机基线 IDAX | 优化后 IDAX | 变化 | 同期 OverlayBD | IDAX / OverlayBD |
| --- | --- | --- | --- | --- | --- | --- |
| xarray/BPO | checkpoint (ms) | 146.019 | 138.583 | -5.09% | 41.892 | 3.308× |
| xarray/BPO | handover (ms) | 101.794 | 91.184 | -10.42% | — | — |
| xarray/BPO | save (ms) | 832.268 | 835.876 | +0.43% | 881.682 | 0.948× |
| xarray/BPO | 平均 restore (ms) | 388.711 | 387.933 | -0.20% | 533.968 | 0.727× |
| xarray/BPO | Tool time (s) | 143.387 | 143.528 | +0.10% | 142.409 | 1.008× |
| xarray/BPO | Tool CPU (s) | 140.671 | 140.824 | +0.11% | 136.046 | 1.035× |
| xarray/BPO | PFN 并集 (MiB) | 4960.006 | 4977.828 | +0.36% | 8742.193 | 0.569× |
| xarray/GRPO | Tool time (s) | 291.976 | 292.097 | +0.04% | 311.153 | 0.939× |
| xarray/GRPO | Tool CPU (s) | 274.649 | 275.288 | +0.23% | 255.421 | 1.078× |
| xarray/GRPO | PFN 并集 (MiB) | 4964.330 | 4973.531 | +0.19% | 7493.754 | 0.664× |
| sphinx/GRPO | Tool time (s) | 58.349 | 59.079 | +1.25% | 65.442 | 0.903× |
| sphinx/GRPO | Tool CPU (s) | 46.700 | 47.067 | +0.79% | 40.687 | 1.157× |
| sphinx/GRPO | PFN 并集 (MiB) | 3062.947 | 3062.678 | -0.01% | 3903.422 | 0.785× |

检查点两轮原始值如下，两轮的 handover 都低于基线两轮，收益也有直接的 EPT 调用消除证据。

| 实现 | 轮次 | checkpoint ms | handover ms |
| --- | --- | --- | --- |
| baseline | 1 | 143.669 | 97.530 |
| baseline | 2 | 148.369 | 106.059 |
| optimized | 1 | 133.913 | 88.012 |
| optimized | 2 | 143.254 | 94.355 |

## 4. 正确性与微基准

| 验证 | 结果 |
| --- | --- |
| `/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v` | PASS，140 项 |
| `/usr/bin/python3 -m unittest discover -s tests/unit -v` | PASS，68 项 |
| `python3 performance/scripts/lightweight_hints_test.py` | PASS，ASAN/UBSAN；范围、代际、淘汰、重放、分配失败、所有权、并发回收 |
| `cargo test --features ublk --bin idax-overlaybd` | PASS，29 项，含 checkpoint 恢复与 FUA 路径 |
| KASAN：`smoke startup-lifecycle branch checkpoint-faults` | PASS，一次完整执行，host kernel diagnostics 为空，runtime 已清理 |
| `python3 scripts/check_git_contents.py --all-history` | PASS，54 commits / 2,005 blobs / 0 violations |

KASAN 使用当前重新构建的内核和优化版 QEMU。在线 wire 检查在 full/source-only 两种模式下各拒绝 10 类非法输入，确认 FD 45→45、失败保持暂停、有效范围覆盖一致；source-only 仍预读 4 KiB，但 `calls=0, kvm-ns=0`。checkpoint 故障注入、分支恢复与代际内容检查继续使用既有验证流程。

默认 Conda Python 3.13 不提供 `os.memfd_create`，首次执行两个既有 writeback 测试报环境错误；改用系统 Python 3.12 后两套测试全部通过，没有改测试跳过该能力。全历史检查原先把已提交的两份 IDAX-next Markdown 计划误判为实验数据，本轮只为该目录直接子层的 `.md` 增加文档例外并同步仓库规范；raw、二进制及 1 MiB 上限保持原规则，没有重写 Git 历史。

复用现有 audit 对全部 24 个正常样本检查冷缓存边界、2 vCPU/3 GiB、O_DIRECT、恢复范围覆盖、共享 PFN、无超时、无 OOM/压力事件、FD/cgroup/runtime 清理；跨系统、跨轮次和优化前后的 168 组终态文件逐字节一致，原始命令一致。对固定参考运行的 62 处退出码差异均为 `0↔141` 的既有 `pipefail + head` SIGPIPE；其中 6 处 stdout 因只读检查命令的后续 `&&` 分支被跳过而不同。没有宣称所有工具 stdout/退出码完全一致，也没有修改原始轨迹消除这些差异。

### 微基准（各一次正式运行）

| k1 history | pending | 基线 checkpoint ms | 优化后 checkpoint ms | 基线 handover ms | 优化后 handover ms |
| --- | --- | --- | --- | --- | --- |
| 1000 | 100 | 67.760 | 67.406 | 8.205 | 7.852 |
| 10000 | 100 | 65.460 | 50.545 | 5.835 | 5.509 |
| 10000 | 1000 | 235.666 | 164.984 | 16.733 | 16.093 |

| 指标 | 基线 | 优化后 |
| --- | --- | --- |
| k3：32 代 checkpoint 均值 ms | 26.902 | 21.193 |
| k3：32 代 checkpoint 中位数 ms | 23.478 | 18.366 |
| k3：第一代 handover ms | 43.518 | 40.888 |
| k3：增量共享 PFN MiB | 1267.051 | 1267.383 |
| k3：保留版本 PFN MiB | 1271.664 | 1273.090 |

k1 验证 checkpoint 后 pending 文件内容逐字节相同，并记录 hot 范围；k3 完成 32 代、保留旧版本重放、共享来源 PFN 一致性及清理，退出时注册页均为 0。没有修改窗口或 mmap 分配器，所以按计划不扩展到 k2-s7。微基准仅一轮，用于检查机制与明显退化。k1 pending=1,000 的 durable 从 213.604 降到 143.557 ms，handover 只减少 0.640 ms；k3 的 durable 均值从 17.900 降到 13.045 ms。大部分 checkpoint 差值发生在未修改的持久化/冻结阶段，不能把这些大幅下降全部归为本次优化，也不为确认它们继续补跑。

## 5. 结论与剩余瓶颈

本轮保留 `handoff_source_only`：Xarray/BPO 的 handover 中位数 **101.794→91.184 ms（−10.42%）**，checkpoint **146.019→138.583 ms（−5.09%）**。它跳过了交接期间父 VM 的整段 EPT 预填，减少 mapping vCPU 上的提前准备工作；收益有限，来源/窗口的实际准备成本仍然存在，GRPO 工具 CPU 高于 OverlayBD 的问题也未解决。保存、恢复、Tool time 与 PFN 的完整对照见第 3 节，不把未修改路径上的微小差异归为收益。

优化后的独立剖面修正了“剩余瓶颈仍然是约 60 ms RCU”的初步判断：RCU 等待大幅缩短，但窗口请求变慢。**等待位置发生了变化，不能把消除的 QMP 时间全部当作净收益，也不能把基线 RCU 墙钟当成固定的注册成本。** 结合两条路径共用 mapping vCPU 的实现，这符合取消长批次预填后调度阻塞减少、部分来源准备转到实际窗口路径的解释；目前没有将窗口等待进一步精确分为 KVM 缺页、I/O 就绪和排队。

剩余首要对象因此是来源/alias 的窗口准备与首次缺页，k1 则是冻结期间的文件系统同步。若开启下一轮，应先分清窗口请求内部的这些等待，再决定是否调整准备时机；不能据早期 RCU 数值直接改注册协议，也不宜继续扩大缓存、预映射范围或改写释放路径。没有证据把剩余成本统称为不可突破的持久化物理下限。

按约定只验证这一个生产候选，完成两轮 Canary、相关微基准和一次 KASAN 后停止；没有围绕 1%–3% 的波动反复调参或补跑。

最后一次独立 checkpoint 剖面的前后对比如下。来源请求覆盖均为 94,134,272 B / 266 ranges，以下耗时包含重叠和父子调用，不可直接相加，也不替代第 3 节正常中位数。

| 诊断项 | 基线 ms | 优化后 ms |
| --- | --- | --- |
| host 来源准备 | 84.535 | 8.949 |
| 该 QMP 批次 KVM EPT 预填 | 75.340 | 0.000（0 次） |
| guest 来源注册/准备 | 76.761 | 57.446 |
| 其中 memremap_pages | 61.137 | 2.378 |
| synchronize_rcu_expedited | 60.983 | 2.246 |
| window_request | 15.197 | 54.641 |
| handover | 106.169 | 91.049 |

QMP 批次的 0 次预填不包含既有窗口自身的准备。窗口请求次数为 74→77，时间增幅远大于次数变化；最新主要剩余耗时落在该路径，不能继续沿用“RCU 仍占 60 ms”的结论。

## 6. 实验边界、复现与证据位置

生产基线是当前提交 `dea72df414c7d04e15886cd8995439c93da65ba3` 的已恢复代码。上一轮留下的 vendor 构建树变更先备份到本地结果目录，再按当前补丁重新准备、构建 basic 内核、QEMU 和 Rust release；检查并确认 AgentENV 的既有依赖补丁已应用。没有 pop stash，也没有接入用户保留的 sidecar/reclaim 文件。

用逐字节复制验证的实现快照固定 A/B：`build/idax-round2/baseline` 与 `build/idax-round2/optimized`；剖面使用 baseline 生产文件与可选诊断钩子的 `profile-baseline`。没有 SHA256 或产物哈希门禁。正常实验串行、固定 24 个物理 CPU / 2.8 GHz，每个 sandbox 2 vCPU / 3,072 MiB；轮次顺序为 OverlayBD→IDAX、IDAX→OverlayBD。保持 min-native-bytes=0、order9、adaptive source、trained descriptors、prepared-binary、envelope bindings、prepare-mode=off、自动 pipeline/retirement、restore reuse 和 RAM writeback。

正式命令由 [`core_agent_suite.py`](../../performance/scripts/core_agent_suite.py) 生成并记录，例如：

```bash
python3 performance/scripts/core_agent_suite.py \
  --output results/idax-round2/optimized-xarray \
  --implementation build/idax-round2/optimized \
  --counts 7 --tasks xarray-6992 --strategies bpo grpo --pairs 2
python3 performance/scripts/core_agent_suite.py \
  --output results/idax-round2/optimized-sphinx \
  --implementation build/idax-round2/optimized \
  --counts 7 --tasks sphinx-7590 --strategies grpo --pairs 2
```

诊断开关及 perf 部署说明见 [`performance/scripts/README.md`](../../performance/scripts/README.md)。仅函数采样使用 `--cpu-profile`，硬件事件另加 `--cpu-counters`；`--checkpoint-diagnostic`、`--read-reuse-probe` 都只用于独立诊断。最初直接将 perf 输出写向 9p 的尝试失败，以及一次 unmount-host 后延迟导入的诊断失败，均已修复并单独保留失败记录；本报告只使用成功重跑的结果。

本机证据保存在 [`results/idax-round2`](../../results/idax-round2/)（原始数据按仓库规则留在本地）：

- `normal-summary.json`：24 个正常样本、两轮中位数、现有审计与终态文件比较；`summarize.py` 为汇总脚本。
- `sample-{sphinx,xarray}/`、`sample-*-summary.json`：最终 guest/host 函数剖面、KVM 增量；`profile-*-process/` 为独立硬件事件诊断。
- `read-sphinx/`：固定文件集的首次 EPT / 热读实验。
- `profile-checkpoint-deep/`、`profile-k1-deep/`：优化前细分证据；`optimized-checkpoint/`：优化后的剩余瓶颈。
- `baseline-{xarray,sphinx,micro}/`、`optimized-{xarray,sphinx,micro}/`：正式 Canary 和微基准。
- `kasan/`、`test-*.log`、`test-git-history.json`：功能与内存安全验证。
- `run-phase1b.sh`、`run-phase1c.sh`、`run-phase2.sh` 和各 suite/CPU 记录：执行命令、顺序、配置与清理证据。
