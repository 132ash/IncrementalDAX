# IDAX / Firecracker Milestone 1.5（fork 时延优化）反馈报告

实验日期：2026-12-06，北京时间。按 Phase 1 → Phase 2 → Phase 3 执行；独立实验脚本、原始样本与结果位于本报告所在目录。

## 1. Phase 1：优化前的逐阶段实测（ms）

| 子阶段 | IDAX early | IDAX late | OverlayBD early / late |
| --- | ---: | ---: | ---: |
| capture | 779.33 | 315.00 | 447.18 / 533.64 |
| 1. parent_resume_thaw | 66.89 | 58.62 | 0.42 / 0.41 |
| 2. child_storage_broker | 142.32 | 107.32 | 106.09 / 17.70 |
| 3. child_fc_launch_fd | 53.66 | 17.49 | 76.30 / 14.05 |
| 4. child_load_window | 258.09 | 49.76 | 6.51 / 7.18 |
| 5. child_resume_vsock_thaw | 1131.88 | 1112.35 | 0.33 / 0.27 |
| 6. child_envd_ready | 60.89 | 67.55 | 166.19 / 227.36 |
| 其他/API/调度余量 | 2.73 | 2.68 | 2.19 / 1.98 |
| 三子全部就绪 | 2495.79 | 1730.77 | 805.22 / 802.58 |

表格取最后完成子分支的阶段时长，不把三子相加。三子存储、FD/窗口恢复和 VSOCK 等待在时间线上重叠；没有逐子完整恢复的隐性串行化。父恢复完成后才允许启动三子，这个安全顺序保留。第三项包含启动和 FD 登记，第四项包含 snapshot load 和窗口恢复；实际 FD 登记发生在 load 之后。

[全部子分支起止区间](results/phase1/fork-stages.json) · [逐轮表](results/phase1/fork-stages.md)

![优化前并发时间线](results/phase1/fork-waterfall.svg)

主要根因是 VSOCK 重连：恢复后第一次连接可能得到 transport ACK，却没有收到 helper 的 status 响应；原实现等待 1 秒 status timeout，再固定 sleep 50 ms。子分支重连覆盖 early/late 捕获后差距的 83.3% / 97.0%。来源只从 4 个增至 8 个，FD 登记约 1–2 ms；三个 broker 的来源准备也实际并发，未改动这两条次要路径。

后续重连 A/B 的 legacy late 样本又暴露出 1379.93 ms 的 load/window 阶段，因此增加第二项定向实验：分开记录 hint 登记、VMA 映射和同步 EPT 预填，并固定 fast 重连，只改变预填预算。原恢复已有 16 MiB 上限，但预算内的同步缺页仍可能造成长尾；它不是对所有历史窗口无界预填。

进一步计时显示本工作负载的 window_count 取值为 [0]，该阶段主要处理 source-only hints。16 MiB 预算样本的 early 同步预填为 189.06–195.32 ms，hint 登记仅 0.21–0.23 ms；128 KiB 预算后预填为 0.18–2.85 ms。late 的同步预填由 32.83–59.08 ms 降为 0.10–0.18 ms，元数据仍全部恢复。重连 A/B 中 late 捕获后比 early 多 1062.35 ms，其中 load/window 差值为 1172.91 ms；其他阶段抵消了部分差值。

**历史 late 比 early 多约 810 ms 的边界：**旧 M1 没有这些子阶段时间戳，无法事后精确分摊。此次同轨迹观测中，late 捕获后的时间反而短于 early，未复现固定差值；重复实验出现重连秒级超时和窗口恢复长尾，两者均有新的阶段证据。不能把旧 810 ms 宣称为已被精确归因，也不能将其视为历史窗口数量线性增长的证明。

## 2. Phase 2：定向优化与开关

- `scripts/broker.py`：仅在捕获后父/子重连时采用短尝试预算（20 ms 起步、最多 250 ms）和快速退避（2 ms 起步、最多 20 ms）。保留 30 秒重试截止时间，以及 status → restore-transaction（事务与 root generation 校验）→ thaw 的原安全协议。
- `scripts/control.py`：握手超时可配置；握手失败立即关闭 reader/socket，防止短重试积累 FD。
- `IDAX_VSOCK_RECONNECT=legacy|fast`：默认 `fast`，`legacy` 保留原 2 秒握手 / 1 秒 status / 50 ms 重试。冷启动连接仍使用原策略。`IDAX_FORK_TIMELINE` 是独立观测开关。
- `src/firecracker/idax.rs` 与 broker：全部来源、窗口 VMA 和 hint 元数据照常恢复；同步 EPT 预填默认限制为整个 VM 共 128 KiB，其余页走原 KVM 按需缺页。`IDAX_RESTORE_PREFAULT_BYTES=16777216` 恢复原预算；参数必须页对齐且不超过 16 MiB，0 表示全部按需。
- 其余代码只增加单调时钟观测、实验入口和汇总。内核、封层/FLUSH、RAM ZERO 导出和 guest helper 未改动。

同一实验宿主机先 legacy 后 fast 的完整轨迹 A/B（ms）：

| 策略 | early 全部就绪 | late 全部就绪 | early 子 resume/thaw | late 子 resume/thaw |
| --- | ---: | ---: | ---: | ---: |
| legacy | 2522.07 | 2984.84 | 1119.69 | 1135.15 |
| fast | 1266.88 | 712.54 | 116.92 | 101.23 |

固定 fast 重连的预填预算 A/B（ms）：

| 预算 | early 全部就绪 | late 全部就绪 | early load/window | late load/window |
| --- | ---: | ---: | ---: | ---: |
| 16 MiB | 1203.85 | 779.83 | 203.63 | 68.50 |
| 128 KiB | 1207.81 | 660.13 | 10.55 | 7.41 |

[逐子 hint / VMA / prefault 耗时与预算](results/budget-ab/fork-stages.json)。两次 A/B 均直接比较七条分支补丁与退出码；最终 PFN/CPU 等守底线指标采用正式四组对照。

[A/B 原始区间与每次失败原因](results/ab/fork-stages.json)。A/B 用于归因；正式结论采用下面两轮交替对照。

优化前 → 优化后两轮中位数（IDAX，ms）：

| 子阶段 | early 前 / 后 | late 前 / 后 |
| --- | ---: | ---: |
| 1. parent_resume_thaw | 66.89 / 17.06 | 58.62 / 10.60 |
| 2. child_storage_broker | 142.32 / 100.68 | 107.32 / 85.09 |
| 3. child_fc_launch_fd | 53.66 / 71.82 | 17.49 / 17.42 |
| 4. child_load_window | 258.09 / 11.24 | 49.76 / 8.65 |
| 5. child_resume_vsock_thaw | 1131.88 / 114.90 | 1112.35 / 108.87 |
| 6. child_envd_ready | 60.89 / 122.06 | 67.55 / 127.66 |

[优化后每轮、每个子分支的时间线](results/phase3/fork-stages.json)

![优化后并发时间线](results/phase3/fork-waterfall.svg)

## 3. Xarray #6992 正式两轮对照

四并发、七分支、每组 104 条原始命令；R1 OverlayBD→IDAX，R2 IDAX→OverlayBD，四组串行运行。2 GHz，KSM/pool/DAMON/GC 均关闭；同一 6.19.9 guest/host 内核、VMM/tools、2 vCPU/2 GiB，正文 O_DIRECT + durable FLUSH。两种镜像先准备，每组前只清空专用 L1 页缓存。

| 指标 | OverlayBD R1 / R2 / 中位数 | M1 IDAX 中位数 | M1.5 IDAX R1 / R2 / 中位数 | M1.5 vs M1 | M1.5 vs OverlayBD |
| --- | ---: | ---: | ---: | ---: | ---: |
| 冷启动 start (ms) | 3714.52 / 2481.41 / 3097.96 | 2637.51 | 2686.85 / 2635.05 / 2660.95 | +0.9% | -14.1% |
| snapshot 总耗时 (ms) | 1898.99 / 1765.74 / 1832.36 | 1153.36 | 967.09 / 979.69 / 973.39 | -15.6% | -46.9% |
| snapshot：save (ms) | 551.21 / 516.48 / 533.85 | 259.07 | 249.66 / 256.43 / 253.04 | -2.3% | -52.6% |
| early fork 三子就绪 (ms) | 834.13 / 824.44 / 829.28 | 2213.26 | 1017.70 / 1185.70 / 1101.70 | -50.2% | +32.8% |
| late fork 三子就绪 (ms) | 886.56 / 749.22 / 817.89 | 2815.55 | 653.32 / 661.92 / 657.62 | -76.6% | -19.6% |
| 总物理 PFN 并集，采样最大值 (MiB) | 4978.50 / 4800.10 / 4889.30 | 3153.86 | 3084.62 / 3128.91 / 3106.76 | -1.5% | -36.5% |
| 文件缓存 PFN 并集，采样最大值 (MiB) | 1078.16 / 1090.05 / 1084.11 | 350.68 | 349.14 / 348.96 / 349.05 | -0.5% | -67.8% |
| cgroup memory.peak (MiB) | 5869.16 / 5655.41 / 5762.29 | 3977.17 | 3929.83 / 3984.28 / 3957.05 | -0.5% | -31.3% |
| 工具累计墙钟 (s) | 231.91 / 227.72 / 229.81 | 228.04 | 227.81 / 228.78 / 228.29 | +0.1% | -0.7% |
| 工具 CPU (s) | 231.42 / 231.11 / 231.26 | 233.49 | 233.21 / 234.20 / 233.71 | +0.1% | +1.1% |

[正式原始样本摘要](results/phase3/p4-lab.json) · [全部指标](results/phase3/comparison.json) · [M1 原始摘要](results/m1-baseline/p4-lab.json)

![五阶段内存观测](results/phase3/memory-stages.svg)

PFN 是 L1 宿主机服务进程与相关驻留 backing 的去重并集，五个采样点的最大值不是连续物理峰值，也不包含全部内核 slab/EPT；连续 cgroup memory.peak 单列。只有一个任务和每种模式两个样本，不作统计显著性推断，也不使用固定百分比门禁。

**与 M1 收益的核对：**IDAX 的 PFN 并集从 3153.86 变为 3106.76 MiB（-1.5%），文件缓存从 350.68 变为 349.05 MiB；本轮 OverlayBD PFN 从旧中位数 5041.84 变为 4889.30 MiB，因此本轮相对节省为 36.5%。工具 CPU 为 233.71 s，较 M1 233.49 s 变化约 +0.09%，本轮相对 OverlayBD 为 +1.1%。这些是两样本观测，不能据此宣称收益比例绝对不变或 CPU 完全相等。

## 4. 正确性和清理复核

- **PASS**：4 子共享新增 32 MiB 文件的全部 8192 页 PFN，逐页坐标与字节相符，分支写隔离。
- **PASS**：snapshot → 删除父 → start snapshot；pause → stop → build_from_paused_state；二次快照。
- **PASS**：报告后复用 32 MiB，明确复用 2304 页；恢复后字节正确。本轮显式 ZERO 83707 页，跳过 ZERO 并正常保存 8965 页。
- **PASS**：seal/root/ram 三个故障边界均终止且不发布快照；同盘 hardlink 保持 inode、删父可读，跨盘 EXDEV 拒绝且零复制。
- **PASS**：7 分支最终补丁逐字节一致，104 条退出码和 22 个 pytest 输出路径的计数一致。原轨迹包含预期失败及未修复候选，PASS 表示回放一致。
- **PASS**：每组删除后 FC/native/broker、ublk、来源 FD 零新增残留，服务 cgroup 清空并删除；外层 VM/临时盘清理，CPU/KSM 恢复。
- **PASS**：真实 Unix socket 的失效 status/重试、校验失败不解冻、截止时间失败、FD 释放；RAM 报告后复用与非连续 image offset 定向测试。
- **PASS**：`check_git_contents.py --all-history` 和新增交付文件 < 1 MiB；未增加 SHA256/产物哈希门禁。

[P3 摘要](results/regression/p3-lab.json) · [逐页 PFN 证据](results/regression/evidence/index.json) · [验证记录](results/validation.json) · [清理记录](results/cleanup.json)

## 5. 收口结论

early fork 中位数由 M1 的 2213.26 ms 降至 1101.70 ms（-50.2%），本轮 OverlayBD 为 829.28 ms（IDAX 为其 1.33×）。
late fork 中位数由 M1 的 2815.55 ms 降至 657.62 ms（-76.6%），本轮 OverlayBD 为 817.89 ms（IDAX 为其 0.80×）。

early 的捕获后就绪段为 440.49 ms，本轮 OverlayBD 为 378.27 ms；剩余端到端差距中 210.19 ms（77.2%）来自 capture。故本轮消除了恢复路径上的秒级等待，late 已优于基线，early 端到端仍未追平。进一步削减 early 差距需要单独评估 capture/handoff，而不是继续修改本轮已降至毫秒量级的窗口恢复。

所有正确性检查通过；内存、保存、任务 CPU 的结论以以上实测值为准。复现命令及开关见 [README](README.md)。
