# 标准宿主下的冷启动、覆盖写与文件布局

2026-12-22 · [验收](ACCEPTANCE.md) · [上轮分段](SPLIT.md) · [计时原值](sprint/measurements.csv) · [复算](sprint/recompute.py)

## 范围

先降低启动和写路径开销，按[同机筛选判据](TUNING.md)检查三个读取顺序各自的左、右读窗和含打开关闭总窗，连续与打乱覆盖各自的含同步总窗，及首保存、写者恢复、增量保存、左恢复、右恢复和双路墙钟六个中位。共 20 项，每项独立不超过 A 的 105% 才考虑扩大。启动、CPU、内存和宿主读写量另列。各图每臂一次，生命周期间的中位跨五张不同图，不能代表重复实验。定制 K 的七项定版要求保持原文。

沿用同次启动的 stock 6.19.9+，无私有调用，2 vCPU、8 GiB，整组 30.5 GiB，禁交换，NUMA 0。Django 镜像、输入夹具、五张零等待计时图及两次发布都核对摘要。A 为原 AgentENV，缓存 Unsafe，持久刷盘保证未知。候选均显式使用 RAM 下层 buffered、根盘直接 I/O、Writeback 和 FLUSH，恢复提示上限 128 KiB，不回收、不额外预热，只验证同机恢复。全部开关独立安装，常规 C 与现有候选未覆盖。

## 改动与作用边界

- 在 tuned 上分别试 [lean](../../../evaluation/setup/lean_build.py) 和 [quick](../../../IDAX_sandbox/src/agentenv-standard/quick.patch)，再组合为 swift。前者关闭 guest 函数跟踪和部分调试功能，控制台终端减为一个，保留必要的 tracepoint 和 kprobe。内核从 43,087,768 B 减到 38,242,424 B。原有函数图诊断仍须用原 guest。后者只给数字 IPv4 的内部明文 envd 连接选择 Rustls，避免初始化本机默认的 TLS 后端。启动确认、失败回退和其他源的策略不变。
- [slim](../../../evaluation/setup/slim_build.py) 在 swift 上启用延迟页描述符初始化、HZ 250、默认控制台等级 4。警告仍进内核日志。三项一起改，未单独归因。将内核定时节拍从 1,000 Hz 调至 250 Hz 可能影响短等待。
- holes 独立从 swift 派生。[发布方](../../../IDAX_sandbox/src/agentenv-standard/holes.rs)只取本次实际封层的显式 ZERO，核对状态、元数据、只读顶层对象和摘要。最近 128 个回执，每个最多 128 段，最短 128 KiB。未命中、跨进程重启、歧义或错代不使用。[VMM](../../../IDAX_sandbox/src/firecracker-standard/holes.rs)在恢复注册前按镜像偏移切分并用私有匿名映射覆盖对应 RAM，映射失败中止恢复。虚拟覆盖量不代表已分配或已省下的物理内存。未把空洞或父层 ZERO 当成本代零页。[五次首次恢复](sprint/zero.csv)均覆盖约 7.69 GiB，下一代每路只覆盖 0 或 4 MiB。
- [placement](../../../IDAX_sandbox/src/agentenv-standard/placement.rs) 只替换 slim 的 idax-native。[构建器](../../../evaluation/setup/placement_native.py)在隔离副本中接入 Hybrid 追加路径。已有 16 个整页的顺序流遇到后续页提前抵达时，按逻辑距离跳开少数位置。原索引写锁内用一个 128 位位图追踪本次实际跳开的空位。只有完整落在这些空位里的迟到请求可以补位，未填满的间隙合计最多 512 KiB，旧的不可达间隙仍计预算。失败、游标不符、恢复截尾时禁用推断，不从已有索引空洞重建，不预分配正文，不新增持久化格式。55 项存储测试包括乱序、补位、512 B 覆写、丢弃、重开与封层隔离。

## 两轮筛选

[读写原值](sprint/measurements.csv)和[逐项判据](sprint/comparison.csv)保留全部失败。下表时间为 ms，读列为左 / 右内窗，左路先执行，右路开始前已核对候选的 1,024 页都驻留。写为整窗。第二轮只增加实质改变过布局的候选，以 slim 同批观察这一变化，同时将 A 放到最后。不能挑选不同批次、不同组的最优项拼接。

| 批次与臂 | 顺读 | mmap | 打乱读 | 连续写 | 乱序写 | 通过项 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 A | 11.01 / 9.58 | 7.90 / 6.01 | 61.80 / 72.41 | 13.35 | 11.64 | 对照 |
| 1 swift | 7.95 / 8.56 | 11.36 / 3.07 | 27.57 / 4.11 | 7.49 | 12.07 | 14 |
| 1 slim | 10.92 / 3.11 | 9.63 / 1.86 | 27.38 / 4.16 | 15.64 | 10.08 | 13 |
| 1 holes | 12.19 / 4.77 | 13.06 / 2.12 | 27.79 / 4.03 | 13.92 | 9.59 | 13 |
| 2 placement | 66.73 / 2.78 | 10.36 / 1.54 | 28.13 / 3.84 | 17.55 | 12.94 | 10 |
| 2 slim | 9.26 / 4.07 | 8.69 / 4.25 | 28.29 / 4.17 | 15.54 | 14.21 | 14 |
| 2 A | 9.05 / 6.93 | 7.47 / 6.61 | 59.77 / 85.34 | 10.78 | 9.14 | 对照 |

[生命周期和资源](sprint/summary.csv)各时间列独立取中位。左、右恢复使用完整分叉耗时 `fork_left_ns` 和 `fork_right_ns`，与逐项判据相同。服务可执行时间另见原表的 `left_ready_ns` 和 `right_ready_ns`。时间单位 ms，最后一列为五张文件小图墙钟之和，单位秒。记录包含全部检查和退出，不代替真实 agent 整图。

| 批次与臂 | 启动请求 | 完整启动 | 首保存 | 写者恢复 | 增量保存 | 完整恢复左 / 右 | 双路完整墙钟 | 峰值 MiB | 合计 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 A | 717 | 1,401 | 1,183 | 587 | 96.9 | 167 / 163 | 169 | 810 | 24.18 |
| 1 swift | 956 | 1,435 | 572 | 175 | 117.1 | 185 / 200 | 201 | 726 | 21.48 |
| 1 slim | 672 | 1,194 | 650 | 173 | 113.1 | 182 / 196 | 197 | 726 | 19.53 |
| 1 holes | 944 | 1,376 | 594 | 171 | 101.3 | 180 / 196 | 197 | 721 | 20.42 |
| 2 placement | 750 | 1,202 | 651 | 170 | 120.8 | 183 / 209 | 210 | 730 | 36.88 |
| 2 slim | 680 | 1,095 | 686 | 176 | 119.4 | 170 / 159 | 173 | 736 | 22.21 |
| 2 A | 685 | 1,102 | 1,174 | 150 | 95.7 | 180 / 187 | 187 | 804 | 19.53 |

- 冷启动的可重复信号是 slim 的请求中位两轮均约 0.67 s，已接近 A。第一轮相对 swift 下降 29.7%。首保存后至退出前的间隙没有消失。第二轮 slim 中位 1,060 ms，A 49 ms。此时 [Timing.retire](../../../evaluation/file_io/timing.py) 仍在父 VM 执行 RAM 和候选状态检查。等待已计入总账，不能当成首次保存本身，也不能跳过。
- [布局](sprint/layout.csv)记录按文件逻辑顺序的物理来源连续段。第二轮 slim 五个写后版本为 137、35、5、38、61 段，placement 为 4、3、4、3、3 段。连续覆盖中，写调用与 fsync 分别为 A 4.76 / 5.97，slim 8.63 / 6.75，placement 8.36 / 9.18。乱序覆盖分别为 4.32 / 4.81、6.78 / 7.41、7.80 / 5.12。压缩来源段数有助于映射连续性，未解决应用写调用和同步等待。同步前仍有用户输入首次触页、目的页分配、跨层缺页，随后仍有块传输和刷盘。
- placement 的顺读、映射两图完整启动 8.946 / 10.989 s，顺读图仅 uname、mkdir、bootstrap 已用 2.130 / 1.199 / 2.199 s。未丢弃这些慢样本。一次顺读左路 66.73 ms，不能用右路 2.78 ms 抵消。独立 gate 也有编译重叠，不能归入无插桩成绩。
- [机制验证](sprint/diagnostics.csv)与[目标 EPT 页](sprint/reads.csv)各含六个候选。检查父退出、两后继隔离、共享同帧、FLUSH、RAM 和实际 FD。外部私有调用与丢失均为零。slim 和 placement 右路初读 1,024 页中顺序 / 映射 / 乱序各有 4 / 1 / 1,024 页仍走按需，保持映射重读仍有 1,024 页。不能用缺页减少量代替延迟。
- **不放大。** 两轮没有任何候选通过 20 项。slim 可供进一步冷启动实验。holes 与 placement 没有足够的端到端证据。保留原默认、不据此追加整图或重复抽样。当前不能证明全局无优化空间。下一项有判别力的实验应当在同一写窗内配对宿主调度、RAM 后备读和块写回完成，或在可复现的保存后停顿中隔离服务重连和客机执行。同步保证、完整反馈和退出检查必须保留。

### 整体差额与父 VM 退出前等待

按[每图原值](sprint/measurements.csv)累加，五图合计的方向发生了反转。第一轮 slim 比 A 少 4.65 s，其中写者恢复合计少 2.65 s，首保存后到开始退出的间隙多 1.58 s。第二轮 slim 比 A 多 2.68 s。此轮间隙合计为 slim 4.619 s、A 0.228 s，相差 4.391 s。其余所有阶段合计 slim 少 1.72 s。这里仅分解已发生的差额，没有扣除等待或改变判据。

[宿主采样](sprint/gaps.csv)限定在首保存结束之后、[开始记录 RETIRE](../../../evaluation/workloads/runner/engine.py#L266-L269)之前。只用 CPU 与内存两个时间戳均在窗口内的样本，少于两个点不推算差值。第二轮 slim 有四个超过 500 ms 的间隙，首末采样之间共 4.162 s。同期父 VMM 累计用掉 14 个 10 ms 的 CPU 节拍，整组 CPU 147 ms，组内 CPU 限流计数增量为零。最长一例为顺读图 1.697 s，覆盖到的 1.625 s 内没有新增宿主重缺页。另两张写图共增加 29 次重缺页。A 的间隙都短于采样周期，未测得期间 CPU 增量。

这批停顿不表现为父 VMM 持续占用 CPU，也没有足够证据归因于重缺页。采样无法区分请求排队、被调度出去、设备等待与 guest 睡眠。下次定位应同时记录父 VM 的命令发送、guest 接收、首字节返回和阻塞位置，保留原核验命令。仅继续精简启动内核无法处理这段等待。

### 两个慢样本与请求拆分

[存储计数](sprint/storage.csv)来自 placement 的每代首次冻结前累计计数，包含应用与系统 I/O。首两张图从启动到首冻的块读累计分别为 3,296 / 31,253 ms，另外三图只有 61 / 787 / 57 ms。慢样本初次采到 VMM 的时刻也已在起点后约 1.1 / 3.0 秒。累计等待含并行、锁等待和调度，会超过墙钟。没有逐请求跟踪，无法把这些时间全算成物理盘阻塞。

五图的首版总段数由同批 slim 的 200 降到 9，写后由 276 降到 17。连续与打乱覆盖最终都只有 3 段，写者冻结前写入均为 2,105,344 B，但对应 111 / 16 次底层写，累计写耗时 99.47 / 2.54 ms，服务同步仅 0.817 / 0.831 ms。后备连续和请求合并是两件事。应先测同批已排队请求的尺寸和索引写锁等待，再决定是否有机会合并，不能为合并人为等待。

**对照限制。** placement 与 slim 的构建差异集中在 idax-native，但重编使用的工作树还包含原生 discard 支持和额外的请求计数。实际没有 discard，旧二进制也没有同口径计数。只能报告布局观察和整组成本，不宜归因为单个源码改动。复现纯单因素实验需同源编译关闭布局的对照。两个写窗仍超限，本轮不为此重跑。

## 复算、覆盖与清理

构建顺序见[运行说明](../../../evaluation/setup/README.md#冷启动和写入布局)。在同一启动内用此前的 stock 能力探测和锁定夹具建立新的仓外私有目录，分别给 quick、lean、swift、holes、slim、placement 执行 gate 和 ept-held。前后两轮脚本摘要分别冻结，前几个独立机制筛选早于全部选择器的接入。每轮计时期间各臂脚本相同。以下命令展示新批次诊断和计时的顺序。

```bash
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.observe "$batch" "$K" quick-buffered lean-buffered swift-buffered holes-buffered slim-buffered
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.tune_cost "$batch" "$K" sameboot A,swift-buffered,slim-buffered,holes-buffered
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.observe "$batch" "$K" placement-buffered
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.tune_cost "$batch" "$K" order placement-buffered,slim-buffered,A
```

原始回执与脚本快照保存在本机私有目录。以下命令只用于原批次，输出目录必须不存在。

```bash
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.sprint.recompute "$original" "$out"
```

复算针对本批锁定的构建、脚本、图、启动与回执，不能直接用于签认修改过的新版本。共 12 个诊断、35 个计时单元。全部正常退出，无强停、遗留句柄、进程、映射、打开文件、挂载或 ublk。已移除重复夹具、临时编译缓存、运行层、临时镜像和已安装的中间组件副本。保留独立安装和 45 MiB 私有材料，1,120 个文件的清单摘要为 `ddff30e5a95a229eac9f4d6e5438d3099b67ef6102dfe46a081c03c12cdf39c8`。清理后九张表均可由原回执逐字节复算。

### 构建与回归

初版 lean 链接缺少必需的跟踪钩子，保留相关接口后构建通过。lean、slim 分别核对 25 个探针符号。quick 服务端通过 44 项定向测试，holes 服务端和 VMM 分别通过 47 和 19 项。placement 存储端 55 项通过。重新核验六个候选的集成安装摘要。入口测试曾发现新增选择器未被 shell 接受，修正后 `evaluation/run.sh test` 通过 15 项，`evaluation/run.sh check` 核对五张图和四个片段。原回归通过 253 项，含此后撤回的 3 项单槽测试。下列命令排除重复入口，当前项数见[后续验收](PARENT.md#回归与清理)。

```bash
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/{standard-kvm,unpatched-host,shale-comparison,late-block-binding}/tests evaluation/workloads/tests evaluation/checkpoint/tests --ignore=evaluation/workloads/tests/test_entrypoint.py --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
```
