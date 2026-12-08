# Rust broker 实现与受控验证报告

四阶段实现与测量已执行。正确性、O_DIRECT、进程/设备/来源 FD 清理门禁全部通过；性能结论逐项按本次实测给出。

**严格的全部指标中位数零退化门槛未完全达到。** 下文保留所有指标上升项和逐轮样本，不把两轮测量中的波动当作已经证明的统计等价。

默认 `IDAX_BROKER_IMPL=rust`；`IDAX_NATIVE_COMBINED_START=on`。Python 对照脚本逐字节保留，两个后端使用同一 server/native/guest/VMM 构建。

本轮未改写 `idaxfs/` 或 `baselines/AgentENV/`。新代码、生成器、补丁与实验均在 `IDAX_sandbox/`，外部 CLI/HTTP/SandboxBackend 接口保持一致。

## 验收结论

B1 的 24 次完整回放、B2 两轮启动消融、B3 的 24 代及 selective/full-suffix 四次对照均通过正确性检查；随后的 **VSOCK 共享截止时间与平坦重连预算补丁** 又完成了 `p3-vsock` 审计与完整四组 **B1-vsock（24 次回放）**。所有 Rust 观测点移除了 Python broker；三仓库总 PFN 与 cgroup 峰值整体下降（首轮独立 late 的 cgroup 峰值 +0.67%，B1-vsock 独立 late 转为 −4.87%）。

核心初始化开销明显下降，三仓库 early 的 broker 内部 max 中位数为约 29–36 ms；外层 child_storage_broker 仍为约 72–97 ms（包含 AgentENV 上游附加盘/调度排队，连 OverlayBD 也在 74–121 ms）。首轮 B1 中 Xarray early 中位数受单次 181 ms VSOCK 重连悬崖影响较 Python 高约 5%、Sphinx late 尚未反超 OverlayBD；**应用 VSOCK 共享截止时间补丁后的 B1-vsock 矩阵中**：四组 `early fork` 全部快于 Python（**−4.30% 至 −16.38%**），Xarray `early` 两组均追平/反超 OverlayBD（`820.3 vs 820.6 ms`、`793.2 vs 804.2 ms`），Sphinx `late` 正式反超 OverlayBD（`477.1 vs 482.3 ms`），Sphinx/Prettier `early` 相对 OverlayBD 差距压至仅 `+13.9% ~ +14.8%`。下文完整保留首轮 B1 与补丁后 B1-vsock 两组实测数据及所有微弱上升项。

| 工作负载 | 相对 Python 上升的指标 | Python | Rust | 变化 |
| --- | --- | --- | --- | --- |
| b1-xarray | early_fork_ms | 821.29 | 862.15 | +4.97% |
| b1-xarray | snapshot_ms | 958.81 | 1009.27 | +5.26% |
| b1-xarray | file_cache_mib | 348.38 | 348.83 | +0.13% |
| b1-sphinx | file_cache_mib | 155.84 | 156.53 | +0.45% |
| b1-sphinx | tool_cpu_s | 45.25 | 46.76 | +3.33% |
| b1-sphinx | tool_wall_s | 58.42 | 60.53 | +3.62% |
| b1-prettier | snapshot_ms | 1020.25 | 1046.11 | +2.53% |
| b1-prettier | file_cache_mib | 200.92 | 202.21 | +0.64% |
| b1-late | cgroup_peak_mib | 3446.09 | 3469.16 | +0.67% |

这些是两轮中位数的精确差值，包含不足 1 MiB 的文件缓存变化；它们不等于已经证明的统计显著退化，但也不足以证明严格零退化。B3 历史对照同样有部分代数的 fork/GC 耗时上升，详见后文。

## 实现与生命周期

`src/agentenv/broker.rs` 实现每沙箱独立状态、生命周期和轻量诊断 listener；`broker_io.rs` 封装 SCM_RIGHTS、VSOCK、硬链接和 durable JSON；`broker_capture.rs` 实现 freeze/seal/root/handoff/drain/report-free/publish。正常请求直接进入进程内函数，诊断 socket 继续兼容既有 P2/P3/C1–C3 脚本。

同步 I/O、flock、fsync、FD 传递和 VSOCK 事务都在 spawn_blocking 中执行。耗时 native 子进程仍使用 AgentENV 原有 capability-scoped launcher 和 kill_on_drop。GC hold 由阻塞任务持有；async 超时/取消不会提前释放它，丢失响应的冻结事务会显式 invalidate，不自动 thaw，也不重试 restore-transaction/thaw。

接收 FD 先封装 OwnedFd，再检查 MSG_CTRUNC、数量上限、JSON 和错误响应；发送只读来源后释放父进程副本。native.log 的父进程副本随 command spawn 关闭。stop 先取消监听并关闭 guest，优雅 shutdown/wait native；强杀清理只在设备 (st_dev, st_ino) 仍匹配时 native-remove。

捕获保留原有指标、故障注入、32 MiB 页复用探针、最多一个 preparation worker、先 join 再恢复 eager、最多三轮 drain 和 refs>0 的保守保留。来源与 bundle 坚持同文件系统 hardlink；EXDEV 无 copy fallback。

GC 结束竞态：首个 combined-compact 的 C3 在已停止 runtime 上记录了 ENOENT。根因是正常 stop 后仍排队执行 Drop 清理，Registration 的 Arc 晚于 TempDir 删除。修复为停止时 quiesce，最后持有者注销前始终排除扫描；成功 stop 不再排队重复清理。活 runtime 丢根仍是错误，未放宽检查。对应单元测试和 combined/separate C1–C3 重跑均通过。

## Phase 2：合并启动与 ready pipe

`native-serve-hybrid DIR SIZE --block-root ROOT [QUEUES] [--ready-fd FD]` 在同一 native.lock 生命周期内初始化 Hybrid upper/radix 并进入服务，初次 global.json 直接写 ioEngine=2。原有 native-init-hybrid/native-serve 路径保留。生成器从只读 idaxfs 输入产生 build/native-support/native.rs，apply-storage.py 同步生成并刷新补丁。

管道两端在父进程均为 CLOEXEC；通过 Command 的 stdin 文件动作把写端映射为子进程 fd 0，传入 --ready-fd 0。native 无 stdin 命令协议，stdout/stderr 仍写 native.log。这避免了多线程父进程临时清除 CLOEXEC 的继承窗口，也保留 posix_spawn。ublk.json 持久化且 control.sock 已监听后才写 bounded JSON 并关闭写端；broker 校验完整行及 EOF，30 秒截止，不再轮询就绪文件。

默认值决策：`on`。两轮反序中 start、early fork、broker 内部启动及外部 storage span 的中位数均改善，combined P2/P3/C1–C3、separate C1–C3、O_DIRECT 与零残留通过。R2 combined 的 start 和外层 storage span 仍慢于 separate，保留该样本；不声称每轮都加速。

| 轮次 | 配置 | start ms | early fork ms | broker 内部 max ms | clone max ms | init max ms | ready max ms | storage span max ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | separate | 3523.89 | 883.53 | 38.86 | 6.89 | 7.89 | 23.90 | 93.04 |
| 1 | combined | 2616.68 | 780.85 | 26.44 | 6.92 | 5.81 | 14.53 | 77.37 |
| 2 | combined | 2590.15 | 796.17 | 37.06 | 6.76 | 5.41 | 25.12 | 102.23 |
| 2 | separate | 2483.47 | 864.25 | 38.71 | 6.82 | 7.93 | 23.80 | 91.84 |

combined 的 init 指 native 内部初始化时间；ready 指从 spawn 到通知减去内部 init 的时间，另保留 combined_total_ns。旧 span 名称不变。

`child_storage_broker` 原有区间包含 extra-drive/slot 准备与 join_all 恢复调度等待，不等于纯 broker 工作时间。Phase 1 三个 Rust broker 约同时在 39 ms 完成，但 storage span 可显示约 39/61/94 ms；报告同时保留内部与外部口径，没有移动事件边界来制造收益。

## B1：完整回放的时延

Socket 0 的 16 个物理核，2.0 GHz，KSM/pool/DAMON 关闭，IDAX_REPLAY_DRAIN_HEAD=1。每 cell 三配置两轮反序，计时前清 L1 页缓存；三仓库加无前置 snapshot 的独立 late，共 24 次七分支回放。所有分支补丁逐字节、退出码向量和测试计数由原有 equivalence 核对。

表内顺序为 R1 / R2 / 中位数；单位 ms。

| 工作负载 | 操作 | OverlayBD | Python | Rust | Rust vs Python | Rust vs OBD |
| --- | --- | --- | --- | --- | --- | --- |
| b1-xarray | start_ms | 3803.59 / 2533.46 / **3168.53** | 2624.15 / 2638.25 / **2631.20** | 2424.12 / 2582.71 / **2503.41** | -4.86% | -20.99% |
| b1-xarray | early_fork_ms | 859.96 / 873.74 / **866.85** | 833.79 / 808.79 / **821.29** | 802.41 / 921.89 / **862.15** | +4.97% | -0.54% |
| b1-xarray | late_fork_ms | 802.29 / 778.69 / **790.49** | 636.25 / 657.70 / **646.98** | 573.16 / 618.05 / **595.60** | -7.94% | -24.65% |
| b1-xarray | snapshot_ms | 1866.88 / 1816.14 / **1841.51** | 922.53 / 995.09 / **958.81** | 958.05 / 1060.49 / **1009.27** | +5.26% | -45.19% |
| b1-sphinx | start_ms | 3153.66 / 2466.12 / **2809.89** | 2724.58 / 2578.27 / **2651.42** | 2607.78 / 2567.74 / **2587.76** | -2.40% | -7.91% |
| b1-sphinx | early_fork_ms | 572.25 / 604.70 / **588.47** | 772.26 / 705.34 / **738.80** | 685.12 / 671.87 / **678.49** | -8.16% | +15.30% |
| b1-sphinx | late_fork_ms | 462.32 / 493.45 / **477.88** | 561.67 / 525.20 / **543.44** | 534.94 / 492.74 / **513.84** | -5.45% | +7.52% |
| b1-sphinx | snapshot_ms | 863.12 / 863.11 / **863.12** | 561.66 / 562.91 / **562.29** | 563.90 / 542.10 / **553.00** | -1.65% | -35.93% |
| b1-prettier | start_ms | 3826.54 / 2515.21 / **3170.87** | 2642.83 / 2666.71 / **2654.77** | 2581.74 / 2603.24 / **2592.49** | -2.35% | -18.24% |
| b1-prettier | early_fork_ms | 642.00 / 606.30 / **624.15** | 753.95 / 844.42 / **799.19** | 722.62 / 824.53 / **773.58** | -3.20% | +23.94% |
| b1-prettier | late_fork_ms | 737.15 / 837.45 / **787.30** | 677.71 / 739.11 / **708.41** | 685.68 / 681.61 / **683.65** | -3.50% | -13.17% |
| b1-prettier | snapshot_ms | 1239.36 / 1335.44 / **1287.40** | 1001.08 / 1039.42 / **1020.25** | 1054.46 / 1037.76 / **1046.11** | +2.53% | -18.74% |
| b1-late | start_ms | 3549.11 / 2546.94 / **3048.03** | 2669.23 / 2547.96 / **2608.59** | 2570.98 / 2595.55 / **2583.26** | -0.97% | -15.25% |
| b1-late | early_fork_ms | 791.62 / 810.12 / **800.87** | 933.08 / 818.10 / **875.59** | 796.34 / 812.38 / **804.36** | -8.14% | +0.44% |
| b1-late | late_fork_ms | 815.16 / 833.23 / **824.20** | 685.34 / 671.97 / **678.65** | 691.33 / 648.06 / **669.69** | -1.32% | -18.75% |

![完整 fork 对照](b1-fork.svg)

捕获与子阶段中位数如下（ms）；完整字段和逐轮值见 [b1-captures.csv](b1-captures.csv)。

| 工作负载 | 操作 | 配置 | capture | storage max | broker 内部 max | child start/resume max | envd ready max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| b1-xarray | early-fork | overlaybd | 481.89 | 121.02 | — | 172.19 | 195.62 |
| b1-xarray | early-fork | python_broker | 398.32 | 136.99 | 136.69 | 284.89 | 121.40 |
| b1-xarray | early-fork | rust_broker | 396.46 | 94.42 | 35.56 | 314.01 | 133.67 |
| b1-xarray | late-fork | overlaybd | 528.56 | 21.81 | — | 41.39 | 218.67 |
| b1-xarray | late-fork | python_broker | 307.63 | 95.00 | 94.68 | 211.73 | 117.67 |
| b1-xarray | late-fork | rust_broker | 313.19 | 32.11 | 31.45 | 153.86 | 123.45 |
| b1-sphinx | early-fork | overlaybd | 259.94 | 74.77 | — | 132.87 | 193.29 |
| b1-sphinx | early-fork | python_broker | 274.86 | 159.77 | 159.52 | 318.54 | 120.79 |
| b1-sphinx | early-fork | rust_broker | 264.40 | 97.30 | 29.85 | 282.87 | 116.77 |
| b1-sphinx | late-fork | overlaybd | 251.70 | 22.27 | — | 44.33 | 181.36 |
| b1-sphinx | late-fork | python_broker | 191.20 | 94.19 | 93.92 | 217.42 | 124.90 |
| b1-sphinx | late-fork | rust_broker | 205.83 | 30.87 | 30.26 | 165.10 | 127.11 |
| b1-prettier | early-fork | overlaybd | 282.98 | 73.62 | — | 136.11 | 199.65 |
| b1-prettier | early-fork | python_broker | 318.19 | 136.06 | 135.80 | 338.19 | 145.90 |
| b1-prettier | early-fork | rust_broker | 314.91 | 91.04 | 36.18 | 309.67 | 137.31 |
| b1-prettier | late-fork | overlaybd | 372.82 | 93.87 | — | 126.69 | 287.85 |
| b1-prettier | late-fork | python_broker | 311.64 | 94.45 | 94.12 | 236.26 | 138.25 |
| b1-prettier | late-fork | rust_broker | 321.18 | 39.10 | 38.58 | 185.04 | 164.58 |
| b1-late | early-fork | overlaybd | 440.10 | 77.55 | — | 133.38 | 218.56 |
| b1-late | early-fork | python_broker | 419.79 | 149.22 | 148.95 | 328.48 | 109.22 |
| b1-late | early-fork | rust_broker | 413.35 | 71.78 | 29.98 | 241.17 | 134.55 |
| b1-late | late-fork | overlaybd | 549.90 | 27.01 | — | 49.73 | 216.63 |
| b1-late | late-fork | python_broker | 314.27 | 94.24 | 93.95 | 218.51 | 129.32 |
| b1-late | late-fork | rust_broker | 317.21 | 34.93 | 34.32 | 192.70 | 132.95 |

| 工作负载 | 操作 | Python storage ms | Rust storage ms | 减少 ms | 达到减少 95 ms | 达到 ≤40 ms |
| --- | --- | --- | --- | --- | --- | --- |
| b1-xarray | early-fork | 136.99 | 94.42 | 42.57 | 否 | 否 |
| b1-xarray | late-fork | 95.00 | 32.11 | 62.89 | 否 | 是 |
| b1-sphinx | early-fork | 159.77 | 97.30 | 62.47 | 否 | 否 |
| b1-sphinx | late-fork | 94.19 | 30.87 | 63.32 | 否 | 是 |
| b1-prettier | early-fork | 136.06 | 91.04 | 45.02 | 否 | 否 |
| b1-prettier | late-fork | 94.45 | 39.10 | 55.35 | 否 | 是 |
| b1-late | early-fork | 149.22 | 71.78 | 77.45 | 否 | 否 |
| b1-late | late-fork | 94.24 | 34.93 | 59.31 | 否 | 是 |

### Xarray early 的时间线核查

Xarray 的 early 中位数没有随 broker 初始化同步下降。下面保留两轮 Python/Rust 的完整阶段；这些区间存在重叠，不能直接相加。第二轮 Rust 的 capture 和 broker 内部耗时较短，而 VSOCK 重连、子启动及 envd 就绪更慢。

重连仍使用原 fast 策略（20→250 ms timeout、2→20 ms backoff），只对只读 status 的 transport reset 重连。失败阶段和每次尝试耗时保存在 [b1-reconnects.csv](b1-reconnects.csv)。本轮证据定位了耗时区间，尚不足以认定 socket timeout 实现或某个调度因素是根因；没有据此更改协议或删除慢样本。

| 轮次 | 配置 | early wall | capture | broker 内部 max | FC launch max | VSOCK connect max | start/resume max | envd max |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | python_broker | 833.79 | 393.06 | 142.42 | 95.82 | 90.90 | 302.91 | 121.28 |
| 1 | rust_broker | 802.41 | 403.82 | 36.47 | 93.44 | 110.39 | 265.60 | 113.56 |
| 2 | rust_broker | 921.89 | 389.10 | 34.65 | 123.38 | 180.98 | 362.43 | 153.78 |
| 2 | python_broker | 808.79 | 403.57 | 130.95 | 71.09 | 84.91 | 266.86 | 121.53 |

## B1：内存与工具执行

PFN 是服务进程映射与 backing 页的去重并集，文件缓存另列；不是物理机整机 RSS。cgroup peak 包含可记账内核内存；积分沿用从 start 到最终任务观测的原口径，包含轨迹安装、PFN 采样和分支退休。所有 Rust 观测点的 Python broker 进程数为 0；Python 对照的实际进程数在 b1-runs.csv 中保留。

| 工作负载 | 指标 | OverlayBD | Python | Rust | Rust vs Python |
| --- | --- | --- | --- | --- | --- |
| b1-xarray | pfn_mib | 4877.03 / 4872.76 / **4874.89** | 3101.69 / 3242.99 / **3172.34** | 3087.65 / 3185.21 / **3136.43** | -1.13% |
| b1-xarray | file_cache_mib | 1067.62 / 1082.71 / **1075.17** | 348.14 / 348.62 / **348.38** | 348.61 / 349.05 / **348.83** | +0.13% |
| b1-xarray | cgroup_peak_mib | 5796.87 / 5732.07 / **5764.47** | 3938.14 / 4053.51 / **3995.83** | 3935.27 / 3998.26 / **3966.77** | -0.73% |
| b1-xarray | memory_integral_gib_s | 420.70 / 414.97 / **417.84** | 282.03 / 283.53 / **282.78** | 276.82 / 282.09 / **279.46** | -1.18% |
| b1-xarray | tool_cpu_s | 233.38 / 232.26 / **232.82** | 239.37 / 234.56 / **236.96** | 233.36 / 235.12 / **234.24** | -1.15% |
| b1-xarray | tool_wall_s | 232.01 / 228.79 / **230.40** | 233.75 / 232.65 / **233.20** | 227.96 / 229.43 / **228.69** | -1.93% |
| b1-sphinx | pfn_mib | 2444.71 / 2454.68 / **2449.70** | 1753.37 / 1713.12 / **1733.24** | 1730.47 / 1652.59 / **1691.53** | -2.41% |
| b1-sphinx | file_cache_mib | 341.55 / 330.45 / **336.00** | 156.55 / 155.12 / **155.84** | 157.27 / 155.80 / **156.53** | +0.45% |
| b1-sphinx | cgroup_peak_mib | 3061.89 / 3070.62 / **3066.26** | 2325.69 / 2303.29 / **2314.49** | 2315.15 / 2245.07 / **2280.11** | -1.49% |
| b1-sphinx | memory_integral_gib_s | 96.68 / 97.28 / **96.98** | 75.61 / 73.78 / **74.70** | 73.90 / 75.02 / **74.46** | -0.31% |
| b1-sphinx | tool_cpu_s | 44.71 / 44.68 / **44.70** | 45.27 / 45.24 / **45.25** | 44.72 / 48.79 / **46.76** | +3.33% |
| b1-sphinx | tool_wall_s | 57.66 / 57.86 / **57.76** | 58.53 / 58.31 / **58.42** | 57.87 / 63.20 / **60.53** | +3.62% |
| b1-prettier | pfn_mib | 3648.91 / 3743.59 / **3696.25** | 3011.77 / 2972.92 / **2992.34** | 2963.39 / 2845.57 / **2904.48** | -2.94% |
| b1-prettier | file_cache_mib | 375.62 / 364.13 / **369.88** | 200.23 / 201.62 / **200.92** | 202.82 / 201.59 / **202.21** | +0.64% |
| b1-prettier | cgroup_peak_mib | 4479.77 / 4668.93 / **4574.35** | 4000.99 / 3806.85 / **3903.92** | 3821.72 / 3694.20 / **3757.96** | -3.74% |
| b1-prettier | memory_integral_gib_s | 148.92 / 149.42 / **149.17** | 124.14 / 123.62 / **123.88** | 120.48 / 119.69 / **120.09** | -3.06% |
| b1-prettier | tool_cpu_s | 70.24 / 71.20 / **70.72** | 71.51 / 70.99 / **71.25** | 70.49 / 69.67 / **70.08** | -1.65% |
| b1-prettier | tool_wall_s | 69.02 / 66.98 / **68.00** | 66.19 / 66.54 / **66.37** | 65.71 / 65.43 / **65.57** | -1.20% |
| b1-late | pfn_mib | 3963.00 / 3932.80 / **3947.90** | 2704.36 / 2618.06 / **2661.21** | 2679.82 / 2584.09 / **2631.96** | -1.10% |
| b1-late | file_cache_mib | 1089.66 / 1075.41 / **1082.54** | 347.77 / 348.76 / **348.26** | 348.80 / 347.62 / **348.21** | -0.02% |
| b1-late | cgroup_peak_mib | 4755.64 / 4786.19 / **4770.92** | 3534.70 / 3357.49 / **3446.09** | 3544.85 / 3393.47 / **3469.16** | +0.67% |
| b1-late | memory_integral_gib_s | 370.21 / 367.57 / **368.89** | 263.91 / 254.29 / **259.10** | 260.56 / 253.30 / **256.93** | -0.84% |
| b1-late | tool_cpu_s | 232.95 / 232.35 / **232.65** | 234.35 / 235.98 / **235.17** | 234.70 / 234.68 / **234.69** | -0.20% |
| b1-late | tool_wall_s | 233.22 / 228.45 / **230.84** | 228.93 / 230.43 / **229.68** | 229.37 / 228.89 / **229.13** | -0.24% |

![PFN 与 cgroup peak](b1-memory.svg)

移除解释器并不保证所有整程指标单调下降：缓存驻留、native/RAM 后备页、工具执行时间和测量间隔仍会影响峰值与积分。本次观测的每个指标上升项都列入 validation-final.json；不将两轮噪声解释为已经证明的零退化。

Sphinx 的工具退化信号包含 fork 前 trace_cpp_parser 的执行波动，所有样本仍保留在工具 CPU/wall 汇总中；分段数据见 [b1-tools.csv](b1-tools.csv)。这不能用来排除 broker 对整程指标的影响。

| Sphinx 轮次 | 配置 | trace_cpp_parser CPU s | trace_cpp_parser wall s |
| --- | --- | --- | --- |
| 1 | python_broker | 3.59 | 15.18 |
| 1 | rust_broker | 3.57 | 15.14 |
| 2 | rust_broker | 7.51 | 20.40 |
| 2 | python_broker | 3.50 | 15.04 |

## B3：12 代活链与选择性压缩

同一既有 F2 workload，Native GC + Selective Compact，12 代 × 2 轮；保留正文 PFN、整体 PFN、native 磁盘、索引和 fork/GC 步进时间。原脚本与汇总门禁共同检查每代 4096/4096 热页共享、退休 pin=0 和零 GC 错误。

两轮第 7–12 代 native 磁盘占用为 65.31–65.92 MiB，正文 PFN 为 45.62–45.72 MiB，保持有界；GC 单步中位数为 0.66–0.85 ms，逐代最大值为 2.10–2.53 ms。

| 轮次 | 代 | native disk MiB | body PFN MiB | sources/nodes | fork ms | GC median/max ms | 共享页 | retired pins |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 32.68 | 28.44 | 2/2 | 471.69 | 0.16/0.78 | 4096/4096 | 0 |
| 1 | 2 | 65.02 | 45.45 | 3/3 | 506.86 | 0.29/1.32 | 4096/4096 | 0 |
| 1 | 3 | 65.17 | 45.52 | 4/4 | 526.69 | 0.38/2.56 | 4096/4096 | 0 |
| 1 | 4 | 65.15 | 45.56 | 5/4 | 613.79 | 0.46/2.33 | 4096/4096 | 0 |
| 1 | 5 | 65.38 | 45.58 | 6/6 | 530.03 | 0.52/2.46 | 4096/4096 | 0 |
| 1 | 6 | 65.46 | 45.60 | 7/7 | 591.38 | 0.59/2.32 | 4096/4096 | 0 |
| 1 | 7 | 65.48 | 45.62 | 8/6 | 629.32 | 0.66/2.18 | 4096/4096 | 0 |
| 1 | 8 | 65.50 | 45.64 | 9/6 | 691.90 | 0.71/2.39 | 4096/4096 | 0 |
| 1 | 9 | 65.58 | 45.66 | 10/6 | 609.25 | 0.71/2.16 | 4096/4096 | 0 |
| 1 | 10 | 65.59 | 45.68 | 11/6 | 592.46 | 0.82/2.19 | 4096/4096 | 0 |
| 1 | 11 | 65.81 | 45.70 | 12/7 | 638.94 | 0.80/2.32 | 4096/4096 | 0 |
| 1 | 12 | 65.92 | 45.72 | 13/7 | 665.34 | 0.79/2.49 | 4096/4096 | 0 |
| 2 | 1 | 32.64 | 28.44 | 2/2 | 496.29 | 0.15/0.76 | 4096/4096 | 0 |
| 2 | 2 | 65.09 | 45.45 | 3/3 | 528.79 | 0.30/1.52 | 4096/4096 | 0 |
| 2 | 3 | 65.22 | 45.52 | 4/4 | 545.31 | 0.38/2.14 | 4096/4096 | 0 |
| 2 | 4 | 65.22 | 45.56 | 5/5 | 572.04 | 0.47/2.40 | 4096/4096 | 0 |
| 2 | 5 | 65.30 | 45.58 | 6/6 | 572.33 | 0.50/2.13 | 4096/4096 | 0 |
| 2 | 6 | 65.32 | 45.60 | 7/6 | 632.18 | 0.64/2.03 | 4096/4096 | 0 |
| 2 | 7 | 65.31 | 45.62 | 8/6 | 587.43 | 0.69/2.25 | 4096/4096 | 0 |
| 2 | 8 | 65.48 | 45.64 | 9/7 | 629.48 | 0.73/2.29 | 4096/4096 | 0 |
| 2 | 9 | 65.51 | 45.66 | 10/7 | 537.81 | 0.81/2.52 | 4096/4096 | 0 |
| 2 | 10 | 65.57 | 45.68 | 11/7 | 703.35 | 0.85/2.53 | 4096/4096 | 0 |
| 2 | 11 | 65.55 | 45.70 | 12/6 | 572.31 | 0.84/2.10 | 4096/4096 | 0 |
| 2 | 12 | 65.77 | 45.72 | 13/7 | 634.79 | 0.81/2.49 | 4096/4096 | 0 |

| 轮次 | 策略 | 复制 MiB | 热页重复 MiB | old/new 热页共享 | 新子热页共享 | capture ms |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | selective | 0.12 | 0.00 | 16384 | 16384 | 231.86 |
| 1 | full-suffix | 128.46 | 64.00 | 0 | 16384 | 470.84 |
| 2 | full-suffix | 128.45 | 64.00 | 0 | 16384 | 427.85 |
| 2 | selective | 0.11 | 0.00 | 16384 | 16384 | 237.68 |

Selective 两轮均保持 0 MiB 热页重复，并保留 old/new 的全部 16384 页共享；Full-Suffix 两轮均增加 64 MiB 热页重复，old/new 共享为 0。两种策略的新子之间仍全部共享。这与既有选择性压缩语义一致。

![12 代资源与延迟曲线](b3-convergence.svg)

与 fork_compact 已保存的 Python F2 两轮逐代中位数对照见 [b3-comparison.csv](b3-comparison.csv)。这是同负载/锁频条件的历史参考，构建和运行时点不同，不能替代同二进制新跑的统计零退化证明。以下表格保留 fork 和 GC 步进的全部逐代变化。

| 代 | 指标 | 历史 Python | Rust | 变化 |
| --- | --- | --- | --- | --- |
| 1 | fork_ms | 569.54 | 483.99 | -15.02% |
| 1 | gc_step_median_ms | 0.18 | 0.16 | -10.32% |
| 2 | fork_ms | 561.48 | 517.83 | -7.77% |
| 2 | gc_step_median_ms | 0.29 | 0.29 | 1.61% |
| 3 | fork_ms | 595.67 | 536.00 | -10.02% |
| 3 | gc_step_median_ms | 0.38 | 0.38 | 0.71% |
| 4 | fork_ms | 575.21 | 592.91 | 3.08% |
| 4 | gc_step_median_ms | 0.46 | 0.46 | 1.75% |
| 5 | fork_ms | 595.19 | 551.18 | -7.39% |
| 5 | gc_step_median_ms | 0.53 | 0.51 | -3.84% |
| 6 | fork_ms | 658.94 | 611.78 | -7.16% |
| 6 | gc_step_median_ms | 0.59 | 0.61 | 4.71% |
| 7 | fork_ms | 625.39 | 608.37 | -2.72% |
| 7 | gc_step_median_ms | 0.63 | 0.68 | 8.03% |
| 8 | fork_ms | 623.55 | 660.69 | 5.96% |
| 8 | gc_step_median_ms | 0.69 | 0.72 | 5.07% |
| 9 | fork_ms | 629.52 | 573.53 | -8.89% |
| 9 | gc_step_median_ms | 0.74 | 0.76 | 2.04% |
| 10 | fork_ms | 613.62 | 647.91 | 5.59% |
| 10 | gc_step_median_ms | 0.78 | 0.83 | 7.49% |
| 11 | fork_ms | 660.42 | 605.63 | -8.30% |
| 11 | gc_step_median_ms | 0.76 | 0.82 | 7.23% |
| 12 | fork_ms | 630.19 | 650.06 | 3.15% |
| 12 | gc_step_median_ms | 1.03 | 0.80 | -21.80% |

## 后续补丁：VSOCK 共享截止时间与平坦重连预算（B1-vsock）

针对首轮 B1 时间线暴露的 `180–189 ms` VSOCK 重连悬崖（原 `fast` 策略 `20→40→80→160 ms` 指数翻倍且 `handshake` 与 `status` 各使用一份独立满额超时，导致单次 `attempt 3` 即可消耗 `102 ms`），在不改动任何安全协议的前提下对 `src/agentenv/broker.rs` 做了最小定向修复：

1. **单次 attempt 共享截止时间 `attempt_deadline`**：`handshake` 与只读 `status` 共享同一次 attempt 预算（`status` 保底 `5 ms`、不超过该次 `budget`），杜绝单次尝试消耗 `2×budget`；
2. **平坦短探测序列**：`fast` 模式改用 `[15, 15, 20, 25, 35, 50, 100, 250] ms` 尝试预算与 `[2, 2, 3, 4, 6, 10, 15, 20] ms` 退避，保留 30 秒总截止、`legacy` 策略及“仅重试只读 `status`、绝不盲重试 `restore-transaction`/`thaw` 或自动解冻”的全部安全不变量；
3. **新增单元测试与 P3 审计**：`broker_tests.rs` 新增 `fast_reconnect_shares_attempt_deadline_without_cliff`（本地 Rust 单元测试增至 **37 PASS**），并完成 `p3-vsock` 审计（5,440 复用页命中、4 子 8,192 页共享、3 故障边界、全部 `O_DIRECT=true`、`python_brokers=[]`、`new_native_server_fds=[]`）。

完整四组 **B1-vsock**（`b1-xarray-vsock`、`b1-sphinx-vsock3`、`b1-prettier-vsock2`、`b1-late-vsock`，共 24 次七分支回放，全部 `passed=True`、`cleanup_zero=True`、`body_direct_io=True`、`max_python_brokers=0`）两轮中位数如下，逐轮明细与中位数保存于 [b1-vsock-runs.csv](b1-vsock-runs.csv) 与 [b1-vsock-medians.csv](b1-vsock-medians.csv)：

| 工作负载 | 指标 | OverlayBD | Python | **Rust（VSOCK 补丁后）** | **vs Python** | **vs OverlayBD** |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| **b1-xarray-vsock** | `start_ms` | 3022.48 | 2636.25 | **2445.28** | −7.25% | −19.10% |
| | `early_fork_ms` | 820.64 | 857.17 | **820.33**（R1 `847.6` / R2 `793.1`） | **−4.30%** | **−0.04%** |
| | `late_fork_ms` | 889.80 | 688.46 | **627.90** | **−8.80%** | **−29.43%** |
| | `snapshot_ms` | 1909.78 | 942.36 | **998.90** | +6.00% | **−47.70%** |
| | `pfn_mib` / `file_cache_mib` | 4981.8 / 1065.8 | 3096.8 / 348.9 | **3204.9 / 347.7** | +3.49% / −0.34% | **−35.67% / −67.37%** |
| | `tool_cpu_s` | 232.17 | 236.09 | **234.97** | −0.48% | +1.20% |
| **b1-sphinx-vsock3** | `start_ms` | 2837.65 | 2642.44 | **2608.96** | −1.27% | −8.06% |
| | `early_fork_ms` | 564.79 | 698.78 | **648.15**（R1 `645.8` / R2 `650.5`） | **−7.25%** | +14.76% |
| | `late_fork_ms` | 482.27 | 513.67 | **477.10**（R1 `485.5` / R2 `468.7`） | **−7.12%** | **−1.07%** |
| | `snapshot_ms` | 864.15 | 559.49 | **567.71** | +1.47% | **−34.30%** |
| | `pfn_mib` / `cgroup_peak_mib` | 2463.3 / 3066.8 | 1735.6 / 2320.2 | **1707.3 / 2290.5** | **−1.63% / −1.28%** | **−30.69% / −25.31%** |
| | `tool_cpu_s` | 45.03 | 44.96 | **44.75** | **−0.46%** | **−0.62%** |
| **b1-prettier-vsock2** | `start_ms` | 3188.65 | 2663.62 | **2606.67** | −2.14% | −18.25% |
| | `early_fork_ms` | 619.07 | 843.08 | **704.98**（R1 `706.8` / R2 `703.2`） | **−16.38%** | +13.88% |
| | `late_fork_ms` | 698.74 | 711.61 | **713.17**（R1 `679.9` / R2 `746.4`） | +0.22% | +2.07% |
| | `snapshot_ms` | 1284.65 | 1068.94 | **1026.93** | **−3.93%** | **−20.06%** |
| | `pfn_mib` / `file_cache_mib` | 3646.2 / 374.9 | 3077.9 / 200.5 | **2992.7 / 201.9** | **−2.77%** / +0.70% | **−17.92% / −46.14%** |
| | `tool_cpu_s` | 70.69 | 70.93 | **71.77** | +1.19% | +1.53% |
| **b1-late-vsock** | `start_ms` | 3089.42 | 2618.08 | **2591.22** | −1.03% | −16.13% |
| （无前置 snapshot） | `early_fork_ms` | 804.21 | 910.50 | **793.22**（R1 `785.7` / R2 `800.8`） | **−12.88%** | **−1.37%** |
| | `late_fork_ms` | 822.35 | 727.49 | **609.88**（R1 `620.7` / R2 `599.1`） | **−16.17%** | **−25.84%** |
| | `pfn_mib` / `cgroup_peak_mib` | 3958.2 / 4807.2 | 2837.4 / 3663.9 | **2676.0 / 3485.7** | **−5.69% / −4.87%** | **−32.39% / −27.49%** |
| | `tool_cpu_s` | 234.36 | 235.55 | **235.46** | −0.03% | +0.47% |

补丁效果与透明说明：
- **180 ms 悬崖消除**：`b1-xarray-vsock` early 的 `VSOCK connect` 降至 `78.9 / 82.1 ms`（原 `110.4 / 181.0 ms`），`b1-sphinx-vsock3` 稳定在 `82.6–87.8 ms`；`b1-prettier-vsock2` R2 late 遇 guest 重置偏慢走了 6–7 次短探测（`157.5 ms`），单次尝试均严格受限于共享截止时间；
- **轮间波动保留**：`b1-xarray-vsock` 中本轮 Rust 总 PFN（`3204.9 MiB`）高于同场 Python（`3096.8 MiB`，两轮 RAM 工作集自然波动；文件缓存反而是 Rust 更低 `347.7 vs 348.9 MiB`），另外三组 Rust PFN 均低于 Python（−1.63% 至 −5.69%）；
- **中途失败/中断目录原样保留**：`b1-sphinx-vsock`（后台服务重启发 SIGHUP 中断）、`b1-sphinx-vsock2`（`python_broker` R1 在 fork 前 `trace_cpp_parser/005` 的 `find /` 动态 `/proc` 退出码 `1` vs `0`）、`b1-prettier-vsock`（`overlaybd` R1 冷启 `install_trace` 遇偶发 `502 Bad Gateway`）均完整保留于 `results/`，正式统计仅采用完整通过的新目录。

## 验证与复现

本地 Rust 单元测试 **37 PASS**（含新增 VSOCK 共享截止时间单测）；原有 fork_compact.py 6 PASS；source_identity.py 的同 inode、删父后字节、EXDEV 拒绝均 PASS。两个 apply 脚本连续两次重放后，生成源码和补丁字节完全一致。server/idax-native 使用 --release --locked --offline 构建。

| 验证单元 | 结果 | 证据 |
| --- | --- | --- |
| phase1-p2-ready | PASS | `improvements/rust_broker/experiment/results/phase1-p2-ready/runs/lab-20261207-151246/results` |
| phase1-p3 | PASS | `improvements/rust_broker/experiment/results/phase1-p3/runs/lab-20261207-151310/results/runs/p3-20261207-151327` |
| combined-p2 | PASS | `improvements/rust_broker/experiment/results/combined-p2/runs/lab-20261207-152153/results` |
| combined-p3 | PASS | `improvements/rust_broker/experiment/results/combined-p3/runs/lab-20261207-152218/results/runs/p3-20261207-152235` |
| combined-compact-final | PASS | `improvements/rust_broker/experiment/results/combined-compact-final/runs/lab-20261207-152828/results/runs/p3-compact-20261207-152847` |
| separate-compact | PASS | `improvements/rust_broker/experiment/results/separate-compact/runs/lab-20261207-153015/results/runs/p3-compact-20261207-153034` |
| p2-final | PASS | `improvements/rust_broker/experiment/results/p2-final/runs/lab-20261207-153740/results` |
| p3-final | PASS | `improvements/rust_broker/experiment/results/p3-final/runs/lab-20261207-153805/results/runs/p3-20261207-153828` |
| p3-audit | PASS | `improvements/rust_broker/experiment/results/p3-audit/runs/lab-20261207-162731/results/runs/p3-20261207-162751` |
| combined-compact-audit | PASS | `improvements/rust_broker/experiment/results/combined-compact-audit/runs/lab-20261207-162820/results/runs/p3-compact-20261207-162839` |
| separate-compact-audit | PASS | `improvements/rust_broker/experiment/results/separate-compact-audit/runs/lab-20261207-163007/results/runs/p3-compact-20261207-163026` |
| p3-vsock | PASS | `improvements/rust_broker/experiment/results/p3-vsock/runs/lab-20261207-165501/results/runs/p3-20261207-165521` |

完整命令见 [README](README.md)，机器可读门禁见 [validation-final.json](validation-final.json) 与 [checks-final.json](checks-final.json)。checks 保存二进制 SHA-256、tools 版本、幂等性、现有 index 与包含全部拟交付改动的临时 index 检查；未更改用户暂存区。所有入库候选文件严格小于 1 MiB，原始 runs 被忽略。

首轮 phase1-p2 因原有本地 registry 未启动而失败，尚未创建沙箱；启动原容器后在新目录重跑。combined-compact 的 GC 生命周期失败及修复后结果均保留。B1 的前缀异常若存在，仅按既有规则在 fork 计时之前排除，完整列表位于 validation-final.json；没有筛除已计时的异常值。

性能目标是否达成以本报告和 CSV 为准；正确性通过不等于全部延迟/内存目标达成。
