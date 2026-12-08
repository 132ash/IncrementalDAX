# IDAX / Firecracker `fork_compact` 优化与验证反馈报告

实验日期：2026-12-07，北京时间。tools 构建为 `0.1.0-idax.10`。

**状态：四阶段实现、规定实验和补充回归已完成；性能目标部分达到。** 23 项存储/GC 测试、6 项 Python 测试、P3/C1–C3、F1–F4、独立 late、16 次文件密度对照和 Sphinx 复测均通过正确性及清理验收。early 相对同构建 M1.5 消融加快 8.29%–16.71%，native 磁盘和正文 PFN 已收敛；整体 PFN 仍随 RAM 历史层增长，Sphinx 约 +1% 的 PFN 信号仍存在，不能宣布“全部性能目标达标”或“严格零退化”。

交付：[复现说明](README.md)、[逐轮 F1 表](f1-rounds.md)、[验收记录](validation-final.json)、[工程检查](checks-final.json)、[PFN 证据索引](evidence/index.json)；图表为 [F1 fork](f1-fork.svg)、[F2 收敛与未收敛部分](f2-convergence.svg)、[F3 共享取舍](f3-tradeoff.svg)。

## 1. Phase 1：根因、消融与默认值

最初仅合并 `prepare-source` RPC 并没有改善 early fork：Xarray 两轮中位数反而从 1157.32 ms 变为 1307.66 ms。计时表明来源 RPC 仅约 8 ms，真正长尾发生在 guest JSON 回复：ranges VSOCK 往返约 253 ms，而内部 ioctl 仅 4.56 ms。旧 helper 直接格式化输出 JSON，每个格式片段都可能成为一次 VSOCK write。1024 行协议单测中旧路径调用 Write 26,632 次，先序列化到有界缓冲再 write_all 只调用一次，协议字节完全相等，含短写与 Unicode 检查。

独立 transport 消融中，仅开启回复合并，Xarray early 中位数从 1156.92 降到 811.63 ms，handoff 从 255.30 降到 28.47 ms。最初加入通用线程池又增加冷启动成本，后改为至多一个待完成任务的普通线程，保留来源准备与 guest handoff 重叠、错误传播及恢复 eager 前 join 屏障。失败方案及全部原始轮次保留在 [Phase 1 摘要](phase1-summary.json) 与 [捕获拆解 CSV](phase1-captures.csv)。

### 1.1 开关消融

下表为修正线程实现后的 Xarray 原始 E1 前缀测试，每配置两轮反序；该测试用于归因，完整七分支回归另见 F1。单位 ms，中位数。

| 配置 | early 三子就绪 | handoff | FIFREEZE ioctl | pre-sync | bundle |
| --- | ---: | ---: | ---: | ---: | ---: |
| 仅 reply batch | 828.14 | 27.77 | 144.57 | 0.00 | 4.31 |
| + handoff batch | 864.70 | 22.86 | 145.66 | 0.00 | 4.32 |
| + bundle batch sync | 873.63 | 22.36 | 147.00 | 0.00 | 3.52 |
| + pre-freeze sync | 937.91 | 24.36 | 26.04 | 123.44 | 3.66 |
| 两个 native 队列 | 987.68 | 23.13 | 238.06 | 0.00 | 3.56 |
| + readiness 快速轮询 | 833.19 | 23.35 | 131.75 | 0.00 | 3.56 |

batch 降低了 handoff 与 RPC 开销，但这组两样本数据没有证明其单独降低端到端时延；bundle 将 fsync 数量从 6 降到 4，局部约省 0.8 ms，也不能解释为整个 fork 的显著收益。pre-sync 把等待移到了冻结前，两个队列则明显增加 freeze 耗时。因此默认保留 **pre-sync=off、queues=1**。readiness 只将旧 20 ms 轮询改为 1–8 ms 退避，没有增加驻留进程或预热 VM。

Prettier 的独立完整七分支 Phase 1 对照也通过：early 中位数 982.77 → 833.27 ms，late 762.74 → 693.66 ms；handoff 218.44 → 22.57 ms，ranges VSOCK 199.89 → 10.51 ms，来源 RPC 约 109 次 → 3 次。最终守底线结论采用包含 GC/compact 的正式 F1。

`phase1-options` 原始矩阵因 Xarray `find` 遍历动态 `/proc` 路径的退出码变化而未通过回放等价性，失败记录未删除。之后只在 **任何 fork 计时之前** 检查该已知前缀，保留八次 find 诊断并用新 VM 重试，最多四次。没有修改原命令、归一化退出码或按时延筛选样本；`phase1-options-stable` 全部通过。

### 1.2 正式 F1 的捕获拆解

同构建 M1.5 开关消融 → 新版，两轮中位数，单位 ms；子分支列为每轮三个子分支中的最大值。重叠阶段不能直接相加。

| 阶段 | Xarray early | Prettier early |
| --- | ---: | ---: |
| FIFREEZE ioctl | 135.40 → 147.02 | 90.84 → 81.82 |
| seal root | 8.21 → 7.61 | 8.18 → 7.37 |
| ranges VSOCK | 83.81 → 11.41 | 159.16 → 10.75 |
| prepare source RPC | 8.18 → 3.36 | 5.77 → 1.98 |
| source ioctl | 0.23 → 0.18 | 0.16 → 0.11 |
| guest handoff ioctl | 6.29 → 6.26 | 7.44 → 7.05 |
| report free | 1.94 → 0.65 | 3.18 → 5.92 |
| bundle publish | 4.47 → 3.40 | 4.95 → 3.98 |
| save | 224.72 → 218.93 | 193.62 → 190.91 |
| child storage broker（最慢子） | 151.27 → 150.85 | 146.18 → 136.30 |
| child clone bundle（最慢子） | 6.50 → 5.21 | 7.59 → 5.52 |
| child native init（最慢子） | 7.61 → 7.77 | 8.73 → 8.54 |
| child native ready（最慢子） | 40.73 → 23.97 | 20.64 → 19.93 |

Xarray 的 prepare-source 调用从 168 降到 6，Prettier 从 106.5 降到 3；ranges 往返次数分别仍为 6 和 14，主要收益来自回复合并和来源准备批次化。bundle fsync 从 6 次降为 4 次。Xarray 冻结前 Dirty 约 9.2 MiB、Prettier 约 7.5 MiB，Writeback 均为 0；冻结区间 native 写入分别约 9.23 / 7.49 MiB，FLUSH 与 FUA 计数增量为 0。累计 write_ns 是并发请求耗时之和，不能当作冻结墙钟时间。

Xarray early RAM 层分配体积从 400.08 降到 388.10 MiB，Prettier 从 339.89 降到 333.28 MiB。逐次零页导出计数也保留在捕获 CSV；这是导出器识别的零页计数，不等同于单次 report-free 新报告页数。报告后的实际复用安全另由 P3 的 6048 页命中证据验证。

子分支冷启动仍占主要开销，native-init 本身仅约 8 ms，不能把整个 broker 区间都归因于初始化 I/O。常驻进程方案需要进一步量化隔离和驻留内存成本，本轮保留每沙箱独立进程。

### 1.3 文件密度补充对照

四类负载各两轮反序，固定 reply batch=on，仅切换 handoff batch；父与三个子分支验证全部文件字节，16 次运行全部通过。以下为 off → on 的两轮中位数，时间单位 ms；完整逐轮值见 [密度对照 CSV](handoff-density.csv)。

| 负载 | 三子 fork | capture | handoff | 来源 RPC 次数 | 来源 RPC 时间 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 4096 × 4 KiB 小文件 | 939.26 → 765.70 | 525.03 → 376.02 | 322.79 → 125.87 | 4104 → 9 | 205.20 → 32.40 |
| 1 × 32 MiB 大文件 | 596.71 → 571.39 | 197.85 → 197.50 | 10.55 → 9.08 | 31.5 → 1 | 1.57 → 0.61 |
| 512 × 4 KiB + 4 × 4 MiB 混合 | 657.23 → 630.60 | 262.32 → 230.87 | 65.24 → 32.01 | 776.5 → 2 | 36.84 → 6.78 |
| 512 × 64 KiB、半数覆写 | 604.22 → 599.12 | 196.03 → 178.89 | 52.08 → 26.87 | 520 → 2 | 24.65 → 5.22 |

小文件端到端改善 18.48%，大文件和混合负载分别改善 4.24% / 4.05%，覆写负载仅改善 0.84%。大文件 capture 基本持平，覆写第二轮的端到端 on 样本也比 off 慢，因此不把局部 handoff 降幅等同于每次 fork 的收益。这些数据支持保留有界批处理默认值，也说明优化效果取决于文件与 extent 密度。

## 2. Native BlockGC、binding drain 与选择性 compact

| 层次 | 核心实现 | 关键行为 |
| --- | --- | --- |
| Guest helper / control | `src/guest-helper/src/main.rs`、`scripts/control.py` | 有界 JSON 回复；ranges 最多 1024 行、内部 ioctl 仍每次 256 行；freeze、handoff、drain 计时 |
| Firecracker | `src/firecracker/idax.rs` | 批量校验、同来源相邻/重叠 hint 合并；线性批次更新；只查询 binding 的轻量接口 |
| Broker | `scripts/broker.py` | 并行 handoff；三 JSON 事务发布；精确退休、槽位 generation 单调递增和 aperture 空洞复用 |
| Guest 驱动 | `src/guest/native_drain.inc` | 冻结态、根 generation/epoch 校验；只驱逐已退役来源的 native XArray 项 |
| 存储 | `src/storage/shared_compact.rs`、`scripts/apply-storage.py` | 低存活率/槽位预算双触发；只搬选中来源的可达页；独立节点合并；原子新根发布 |
| AgentENV | `src/agentenv/native_gc.rs`、`src/agentenv/idax.rs` | budget=64 增量 GC；事务排除、租约刷新、与 RAM 祖先链分离的 native bundle 生命周期 |

### 2.1 不变量

正文复制与读取仍用 O_DIRECT，持久 FLUSH、显式 zeroed RAM、同盘 hardlink、跨盘 EXDEV 拒绝和捕获失败终止语义均保留。compact 对每个选中来源的可达物理 4 KiB 页只复制一次，保留部分扇区边界，跳过全零页；没有改动的来源继续使用原 inode。写出新文件、同步文件与目录、原子发布新根，最后再转交 image.json 发布事务；故障不会改写旧根。

实际基础镜像的 slot 0 不参与来源或节点合并，即使后来所有基础数据都被覆盖，也不将它重新分配给后缀。新增可选 `protected_prefix` 元数据使**没有基础镜像的新空盘**保留原来的槽位复用行为；旧格式缺少该字段时默认保护基础前缀。完整旧测试曾发现无条件预留空槽导致越界/槽位增长，已修复，并补了空盘 40 代自动合并与旧格式兼容验证。

GC 只扫描登记的 runtime native / idax-restored 或已退役 managed bundle。当前 image/root/upper 和 VMM bindings 受保护，创建/恢复/捕获事务阻止扫描；发布仓库与基础 cache 位于候选范围外。暂停、发布中及子分支拥有各自 hardlink/租约。只读 FD 持共享 flock，删除时验证目录身份、nofollow 打开文件、核对 inode、尝试非阻塞排他 flock，再次核对并 unlink、批量目录 fsync。每步包括非候选目录项在内最多扫描配置预算，不因目录大而无界扫描。

native bundle 的生命周期单独计数；RAM 快照仍可保留祖先链，已经不再需要的 native hardlink 不再因此永久保留。运行中的老兄弟有自己的链接及 FD，compact 不影响其原始数据。

drain 只在 freeze 后操作，跳过 dirty/writeback、`VM_LOCKED` 和真实 GUP/别名引用。解除文件 PTE 时不丢弃私有匿名 COW；TLB 完成后再次检查引用；仍被 pin 的来源保持 binding 与 FD。只读 status 允许重连重试，`restore-transaction` 和 thaw 等变更操作不做盲重试，也不自动解冻失效事务。

### 2.2 计数与开关

完整开关、范围和默认值见 [README](README.md#默认策略与计数口径)。GC 的 `removed_bytes` 是链接逻辑字节；`reclaimed_disk_blocks_bytes` 仅计 GC 删除最后链接时的 st_blocks。若最后链接由沙箱 TempDir 删除，使用实际磁盘下降记账，不能强归给 GC。`pending_candidates` 仅表示已扫描发现的待回收项。F2 同时记录按 inode 去重的 native 占用、全存储占用和退役后 PFN，不把 RAM 历史层算作 native 泄漏。

## 3. F1：三仓库完整回归

三仓库与无前置 snapshot 的独立 Xarray late 对照均通过，共 24 次完整七分支回放。每组 OverlayBD / M1.5 开关消融 / 新版各两轮反序，4 并发，补丁逐字节、退出码向量和 pytest/Jest 计数一致。逐轮值见 [F1 两轮表](f1-rounds.md)，完整数值见 [原始 CSV](f1-runs.csv)、[比较 CSV](f1-comparison.csv) 和 [捕获拆解](f1-captures.csv)。

公平条件：独占嵌套 L1 KVM，16 物理核锁定 2 GHz，KSM/pool/DAMON 关闭；相同 6.19.9 内核、VMM、tools、2 vCPU / 2 GiB 沙箱。每 cell 清理页缓存，实验之间恢复频率和 KSM，没有同时构建或其他基准。同构建 `m1.5` 关闭本轮开关作消融，不是历史提交重编译。历史 M1.5 Xarray early 1101.70 ms 仅供参考。

版本边界：原三仓库 F1、独立 late、P3/C1–C3 和 F3 使用最终 `.10` guest/VMM/tools 及原 GC 收尾错误分类；之后只修复 AgentENV 退休目录并发 ENOENT 的幂等处理，并重建 server。F2-final、F4-final、密度对照与 Sphinx 复测使用该修复；guest/VMM/tools 和热路径优化没有改变。观察器同时修复了旧恢复描述的根识别，最终 F2/F4 均从头复跑，旧失败记录保留。

以下为两轮中位数；原始异常样本全部计入。

| 仓库 | 指标 | OverlayBD | M1.5 消融 | fork_compact | vs 消融 | vs OverlayBD |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Xarray | early (ms) | 781.11 | 937.44 | 859.74 | -8.29% | +10.07% |
| Xarray | late (ms) | 867.80 | 694.88 | 679.20 | -2.26% | -21.73% |
| Xarray | snapshot (ms) | 1890.67 | 1026.27 | 959.93 | -6.46% | -49.23% |
| Xarray | PFN (MiB) | 4987.71 | 3143.82 | 3151.30 | +0.24% | -36.82% |
| Xarray | 文件缓存 (MiB) | 1088.81 | 349.69 | 347.99 | -0.49% | -68.04% |
| Xarray | cgroup peak (MiB) | 5980.46 | 4001.00 | 3973.43 | -0.69% | -33.56% |
| Xarray | Tool CPU (s) | 234.03 | 233.83 | 234.20 | +0.16% | +0.07% |
| Sphinx | early (ms) | 591.33 | 872.77 | 761.44 | -12.76% | +28.77% |
| Sphinx | late (ms) | 499.26 | 548.30 | 542.33 | -1.09% | +8.63% |
| Sphinx | snapshot (ms) | 880.16 | 591.35 | 560.63 | -5.20% | -36.30% |
| Sphinx | PFN (MiB) | 2463.27 | 1742.09 | 1759.99 | +1.03% | -28.55% |
| Sphinx | 文件缓存 (MiB) | 340.65 | 155.84 | 156.66 | +0.52% | -54.01% |
| Sphinx | cgroup peak (MiB) | 3080.86 | 2323.06 | 2326.32 | +0.14% | -24.49% |
| Sphinx | Tool CPU (s) | 44.77 | 45.01 | 47.36 | +5.23% | +5.79% |
| Prettier | early (ms) | 628.97 | 998.43 | 831.57 | -16.71% | +32.21% |
| Prettier | late (ms) | 734.48 | 804.33 | 739.25 | -8.09% | +0.65% |
| Prettier | snapshot (ms) | 1230.62 | 1104.00 | 1084.09 | -1.80% | -11.91% |
| Prettier | PFN (MiB) | 3587.13 | 3019.92 | 2962.83 | -1.89% | -17.40% |
| Prettier | 文件缓存 (MiB) | 374.01 | 200.31 | 201.53 | +0.61% | -46.12% |
| Prettier | cgroup peak (MiB) | 4451.80 | 3890.51 | 3792.70 | -2.51% | -14.81% |
| Prettier | Tool CPU (s) | 70.19 | 71.09 | 69.75 | -1.89% | -0.63% |

early 较消融降低 8.29%–16.71%，仍比 OverlayBD 慢 10.07%–32.21%。Xarray early handoff 从 104.24 降到 23.53 ms，ranges 往返从 83.81 降到 11.41 ms；最慢子分支 storage broker 仍约 151 ms。snapshot 与相对 OverlayBD 的主要内存收益保留，表中小幅增加也原样列出。

无前置 repository snapshot 的独立 Xarray late 为 OverlayBD **784.08 ms**、消融 **845.72 ms**、新版 **703.03 ms**，相对消融 −16.87%、相对 OverlayBD −10.34%。原 E1 顺序新版为 679.20 ms；前置 snapshot 改变捕获状态，两种口径分别报告。

### 3.1 Sphinx CPU/PFN 复测

原两轮新版 CPU 为 49.38 / 45.35 s。第一轮在任何 fork 之前的 `trace_cpp_parser/007` 消耗 5.14 s，而原来其余新版/消融样本约 0.91–0.95 s；详见保留全部命令的 [CPU CSV](sphinx-command-cpu.csv)。完整总量保留异常样本，没有删除或校正。另两轮完整回放的六次运行均通过，以下单独列出复测中位数，不覆盖前表。

| 复测指标 | OverlayBD | M1.5 消融 | fork_compact | vs 消融 |
| --- | ---: | ---: | ---: | ---: |
| early (ms) | 577.14 | 936.91 | 727.38 | -22.36% |
| late (ms) | 483.97 | 543.64 | 536.16 | -1.38% |
| snapshot (ms) | 868.15 | 601.41 | 575.39 | -4.33% |
| PFN (MiB) | 2474.05 | 1752.97 | 1778.93 | +1.48% |
| 文件缓存 (MiB) | 341.28 | 155.93 | 156.26 | +0.21% |
| cgroup peak (MiB) | 3066.73 | 2319.05 | 2343.19 | +1.04% |
| Tool CPU (s) | 44.83 | 45.12 | 45.05 | -0.15% |
| Tool wall (s) | 57.89 | 58.43 | 58.07 | -0.62% |

复测新版 CPU 原始值为 44.93 / 45.17 s，消融为 45.38 / 44.86 s，未重现原来的约 4 秒增量；对应 `trace_cpp_parser/007` 为 0.899 / 0.931 s。将原始与复测共四轮全部保留后，新版/消融 CPU 中位数为 45.26 / 45.01 s（+0.56%），PFN 为 1759.99 / 1742.09 MiB（+1.03%）。

PFN 增加信号尚未消除。复测终态正文 PFN 两种实现均为 104.98 MiB，索引约 4.53 MiB；增加不来自被合并正文的重复缓存。原两轮在 late fork 就绪时总 PFN 基本相等，差距主要在后续工具运行后出现；复测轮间波动也较大。现有证据不能将其归因于某个优化开关，也不足以宣称严格零退化。保留该限制，避免用 CPU 复测正常掩盖内存结果。

## 4. F2：12 代活链与空间收敛

[最终矩阵](results/f2-final/p4-lab.json) 三种策略各两轮反序、共 72 代均通过。每代原地覆写 16 MiB 热点与一个 16 MiB 交替槽，保留一个新的 16 KiB 文件；两个子分支逐页比较全部 4096 个热点 PFN，删除父与一子，保留一子继续推进。GC 预算 64、间隔 1000 ms，每代退役后静置 3 秒。

空间数值为两轮对应代次的中位数，时间为各策略 24 个代次的中位数；compact 时间仅统计实际发生的 20 次合并。全部逐代原始值与 RAM/native 拆分见 [F2/F4 CSV](f2-generations.csv)。

| 策略 | 第 1→12 代 native 磁盘 (MiB) | 第 1→12 代正文 PFN (MiB) | 第 1→12 代整体 PFN (MiB) | 来源/节点峰值 | capture / compact / GC 步进 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| GC off + Compact off | 32.64 → 387.72 | 28.20 → 205.48 | 427.59 → 1552.34 | 13 / 6 | 110.53 / 0 / 0 |
| Native BlockGC only | 32.64 → 386.29 | 28.20 → 205.48 | 415.63 → 1580.11 | 13 / 6 | 113.08 / 0 / 0.59 |
| Native GC + Selective Compact | **32.65 → 65.74** | **28.20 → 45.48** | 423.49 → 1390.55 | 13 / 8 | 129.11 / 11.02 / 0.61 |

仅 GC 时，少量合法存活扇区持续钉住旧正文，最终 GC 实际回收仅约 1.34 MiB（主要是索引/元数据）。compact 两轮分别回收约 323.76 / 323.38 MiB，native 磁盘与正文 PFN 在前几代后进入平台；第 12 代相对 GC-only 分别减少约 **83.0% / 77.9%**。全部代次的新子分支共享率为 4096/4096，首代小文件仍逐字节正确。

这并不免费：capture 中位数增加 16.03 ms（约 14.2%），两子 fork 总时延从 599.63 增至 614.58 ms（约 2.5%）。12 代中每代仍产生合法新增小文件，来源数尚未碰到默认 24 槽预算；槽位回落由 F4 和 300 代测试独立验证。

**整体 PFN 尚未收敛。** compact 的 RAM backing PFN 从 167.82 增至 1111.69 MiB，整个存储目录（含镜像缓存、RAM 历史层）从 8104.75 增至 9083.86 MiB。此次 native 回收并未消除 RAM 快照历史层增长；不能把正文 PFN 的平台曲线当成整个 VM 的平台曲线。

四次启用 GC 的运行共 1013 个步进，最大扫描 64 项、零错误；完整销毁期间实际遇到 8 个并发删除条目，均记为 `already_removed`，未计入 GC 回收字节。所有运行清理与宿主频率/KSM 恢复通过。最初的失败/诊断记录保留在 [f2](results/f2/p4-lab.json) 与 [f2-observer](results/f2-observer/p4-lab.json)，最终表格仅采用修复后的完整新矩阵。

## 5. F3/F4：共享取舍与槽位突破

F3 两策略各两轮反序，四次均通过。两个高存活热层各 32 MiB，两个碎片层各 32 MiB 并保留 32 KiB 小文件；老兄弟与两个新子共存时，直接比较全部热页 PFN。原始值见 [F3 CSV](f3-runs.csv)。下表为两轮中位数。

| 指标 | Selective | Full suffix |
| --- | ---: | ---: |
| 老/新分支间额外热页 (MiB) | 0 | 64 |
| 正文复制 (MiB) | 0.090 | 128.455 |
| compact (ms) | 13.08 | 249.62 |
| capture (ms) | 232.61 | 480.63 |
| 共存 → 老兄弟退出 native 磁盘 (MiB) | 193.93 → 129.37 | 258.74 → 129.16 |
| 共存 → 老兄弟退出整体 PFN (MiB) | 2159.98 → 1911.24 | 2268.59 → 1938.32 |

两种策略的新子分支之间均共享全部 16,384 个热页；selective 与老兄弟也共享全部热页，full suffix 与老兄弟的这些热页无物理共享。老兄弟仍读到原碎片正文，退出后全部被合并来源链接清理。共存磁盘/PFN 覆盖整个服务进程组，包含继续存活的父 VM；差额同时包含删除老 VM 的内存，因此 **64 MiB 热层额外 PFN** 采用直接逐页对照单独证明。

最终版本的 [300 代存储测试](results/storage-300-final.json) 已通过：每代全盘逐字节相等，基础 inode 保持，实际 ImageFile checkpoint 与 budget=64 collector 联动。24 次自动合并，活跃来源峰值 23、节点峰值 2，native 分配空间峰值 1,904,640 字节（约 1.82 MiB）；第 300 代为 13 个来源、1 个节点、1,499,136 字节。

预算 4 的 [最终真实 VM 12 代结果](results/f4-final/p4-lab.json) 也已通过：**5 次自动合并，正文/节点槽位峰值均为 3**，每代两子分支共享全部 4096 个热点页，首代与当前代小文件逐字节正确。5 次复制量为 48.59–48.89 MiB，耗时 100.88–106.13 ms；这是为了演示槽位回落而刻意收紧预算的开销，不应替代默认预算 24 的性能数据。完整 255 个 GC 步进无错误，清理与宿主恢复通过。

## 6. 正确性与边界复核

- 23 项存储/GC 测试全部通过：10 种覆写模式、零区与部分扇区、旧根、300 代、独立节点合并、空盘/旧格式兼容、发布故障、预算/租约/事务/损坏元数据和 symlink 检查。
- 6 项 Python 单测通过：异步来源错误先 join 再恢复 eager、发布顺序及故障、退休条件、槽位代次、只读 status 重连，以及区分旧恢复描述与当前 live root。
- 最终完整 P3 通过：4 子 8192 页共享、写隔离、snapshot 删父再恢复、pause/stop/恢复、seal/root/ram 三故障；报告后 32 MiB 复用中实际命中 **6048 页**，恢复字节正确。
- C1/C2/C3 已通过：小残余解除、老兄弟读取与清理、私有 COW、真实 GUP pin 保留及释放后回收，最终构建复跑已通过。
- 同盘 inode 保持且删父可读，跨盘 EXDEV 且零复制通过。
- Clippy 完成，新代码告警已清理；保留原有依赖中的弃用及风格告警，没有为此改写外部源码。
- 三仓库及独立 late、Sphinx 复测共 30 次完整回放，补丁逐字节、退出码、测试计数一致；326 个正文 I/O 观测点均为 O_DIRECT。
- 最终矩阵 3025 个 GC 步进全部无错误、未超预算；各运行进程/ublk/FD/cgroup 清理通过。宿主 32 个频率策略与 KSM 已恢复，实验临时启动的 registry 已恢复停止状态，宿主无本轮 VM/server 与 native FD 残留，见 [清理记录](results/host-cleanup-final.json)。
- `check_git_contents.py --all-history` 检查 57 个历史提交、2329 个唯一 blob，零违规；待入库文件另行检查，全部小于 1 MiB。超过上限的重复观测数组无损保留在忽略的原始目录，摘要指向完整原件。
- 三个 apply 脚本再次运行后 35 个输出文件逐字节相等；内核布局检查通过。没有改动外部 checkout 的源文件或已有历史实验结果。

`mlock()` 在当前 `VM_MIXEDMAP` 上返回成功但不设置 VM_LOCKED；该行为由内核 mlock_fixup 和 guest VmLck=0 验证。C3 因此使用 vmsplice pipe 的真实 GUP 引用，观察到旧 binding refs=1，释放 pipe 后 refs 清零、全部旧来源链接删除。报告不将 mlock 的成功返回当作锁页证据。

失败实验均保留：最初仅 RPC 合并未加速；动态 find 前缀退出码变化；报告后复用测试没有命中已报告页；保存后只读 status 收到残留 transport reset；mlock 空操作、测试确认文件创建/写入的竞态，以及已释放 inode 被 RAM 状态文件复用造成的错误判定。各项修复都保留原有正确性断言的目的，没有弱化逐页字节/PFN、pin、故障终止或清理检查。

销毁竞态补充：首次 F2 完整矩阵中，只有两轮 GC-only 的最后一个收尾步骤报告已退休 managed bundle 的 ENOENT；测量内步骤均通过。最终 RAM 祖先 TempDir 销毁与 NativeGC 读取旧目录项并发时，现将严格限定的退休目录 ENOENT 记为 `already_removed`，不记入 GC unlink/回收字节；活跃目录缺失、身份改变及其他 I/O 错误仍报错。确定性目录迭代竞态测试与完整 F2 复跑均已通过，最终矩阵确实观察到 8 次正确分类的并发删除。

PFN 导出器重新核对 99 组完整记录，覆盖 F2/F4 的全部 84 个代次、P3 四子与仓库恢复、C1/C2/C3 及 F3 新子共享；[坐标样本 CSV](evidence/pfn-samples.csv) 给出 1761 行首尾/中间页样本，索引指向每组完整原件。F3 还逐页核对新旧分支的 8192 页热层，不用抽样替代共享率。

剩余边界明确保留：early 仍慢于 OverlayBD；主动 compact 增加 capture 停顿；Sphinx 小幅 PFN 增加未消除；RAM 祖先层不在本轮 native compact 范围，整体活链内存未形成平台；同盘 hardlink 是共享前提，跨盘仍明确返回 EXDEV。这些是当前实测限制，不归入已通过的正确性验收。
