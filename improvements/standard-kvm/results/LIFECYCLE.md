# 新镜像首次启动、写者恢复与增量冻结

**部分通过，保留显式实验，默认不变。** 相对已优化父机等待的 handoff，组合版十图累计 58.97 → 40.66 秒。冻结 ioctl 中位 46.94 → 1.83 ms，写者完整恢复中位 172.86 → 156.08 ms。两次新建镜像后的首次启动仍需约 4.3 秒。顺读和 mmap 有回退，不进入多任务 rollout。

## 范围与标准

2026-12-22 · [原计划](../OPTIMIZATION.md) · [上一批父机等待](PARENT.md) · [逐图数据](lifecycle/measurements.csv) · [复算](lifecycle/recompute.py)

目标是缩短新转换后的首次启动、降低写者恢复波动和增量保存期间的冻结开销。父 VM 仍在检查后退出。仅限本机可恢复的 C 与 AgentENV。保留旧的 20 项各自不超过对照 105% 的筛选条件，慢图不剔除。以每图 START、启动后的工作、写者完整 FORK、冻结 ioctl 及整个保存创建分开计量。五图的最大最小值用于描述样本范围，不能作为稳定的尾分位估计。

- H 为 [handoff](PARENT.md)，`--standard-handoff buffered`，构建 `864739ab1818…`。R 仅加 `--guest-expedited`。客机仍执行相同的文件系统冻结、同步、快照、解冻与确认。[启动和恢复](../../../evaluation/workloads/runner/vm/damon.py)沿用已有命令核对 `rcupdate.rcu_expedited=1` 以及两个 normal 选项为 0。H 也在同一步读回关闭状态。开关进入镜像缓存键。加速模式影响整个 guest 内的 RCU 同步，有增加跨 CPU 中断的可能，未更改宿主策略。
- W 是 `--standard-wake buffered --guest-expedited`，构建 `83b89b9a993d…`。相对 R [仅换 server](../../../evaluation/setup/wake_build.py)。[服务补丁](../../../IDAX_sandbox/src/agentenv-standard/wake.patch)在不可变镜像层已就绪、原生基底未命中时，对本镜像的普通下层文件提交 `SYNC_FILE_RANGE_WRITE`。无 WAIT 标志，仍可能因分配或限流在调用内耗时。保留原有同步和零驻留检查。提交失败不改变数据路径，记录提交数供试验核验。读取 broker 元数据改用 BufReader，发布用 BufWriter 且显式 flush 后执行原有文件同步、重命名与目录同步，未放松身份核验。
- A 为 AgentENV `002da4204b68…`，仅正序有同批对照。A 使用 Unsafe，断电承诺未知。其余采用根盘 Direct I/O、RAM 下层 buffered、Writeback，实测 FLUSH。四组均在同次启动的标准宿主 6.19.9+，NUMA 0、CPU 8 至 54 偶数核，每 VM 2 vCPU / 8 GiB，整组 30.5 GiB，禁 swap，Django 固定镜像、4 MiB 夹具、零录制等待、零目标后备驻留。新批次在 `/var/tmp` 本机 SSD，未跨盘拼接成绩。没有引入页池、原位提交、宿主 KVM 改动、全局清缓存、额外预热或人工等待。

按[同一调度](../scripts/tune_cost.py)依次执行顺读、映射读、打乱读、连续覆盖和打乱覆盖。第一轮每图顺序 H、R、W、A，反序 W、R、H。每轮每臂独立准备，之后五张图使用相同不可变输入，每图都重新启动并执行既有逐文件冷态核验。首次建镜像与每次冷态检查在 START 前，另列成本。各图在第一轮中按臂交错，后一臂的转换也可能影响下一张图的磁盘状态。五个不同输入各一次，不能排除时段和顺序影响。

## 诊断方法

[整盘诊断](../tests/cold_disk.py)在独立 tracefs 实例采集本机 LVM 底盘的 insert、issue 和 complete。仅保留相对时间、类型、大小、排队及服务时长。按操作方向、起始扇区和长度配对，相同位置并发或跨跟踪边界可能失配。每段统计按 issue 入窗计数，并集裁剪到窗口，不把并发服务时长相加当作墙钟。整盘包含其他进程，不能把每个请求归给当前 VM。命令子段按记录时长推算，偏差上限见[明细](lifecycle/disk.csv)。旧探针记录了跟踪条数，未记配对异常计数。新探针首图配对完整，次图出现一次重复 issue 和一次无对应 issue 的完成，保留标记。

写者另用 `IDAX_FORK_TIMELINE` 跟踪顺读图和连续覆盖图，核对每个恢复的 128 KiB 预算。按单调时钟取 writer 的 FORK 内完整子段。[时间线](lifecycle/timeline.csv)中的元数据复制包含于存储准备，连接包含于恢复和解冻。无逐请求跟踪的计时图仍按完整墙钟统计，未扣除任何探针开销。

## 结果与取舍

[同批汇总](lifecycle/summary.csv)中，启动和整图按五次合计秒，其余为五图中位毫秒。H、R、W 仅为本文缩写，与早期同名策略无关。A 无同口径的冻结 ioctl 计时。

| 顺序与路径 | 启动 s | 整图 s | 写者恢复 | 增量冻结 | 增量保存 | 首次保存 | 保存后等待 | 双路恢复 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 正序 H | 21.72 | 34.04 | 169.47 | 42.39 | 115.08 | 617.77 | 85.63 | 190.10 |
| 正序 R | 8.06 | 19.84 | 171.32 | 1.55 | 70.84 | 593.91 | 94.65 | 204.45 |
| 正序 W | 8.35 | 19.89 | 162.49 | 1.87 | 61.62 | 576.86 | 86.39 | 193.00 |
| 正序 A | 6.84 | 20.31 | 151.04 | — | 99.55 | 1164.40 | 48.12 | 172.11 |
| 反序 W | 9.60 | 20.77 | 153.37 | 1.69 | 56.60 | 572.45 | 85.16 | 170.11 |
| 反序 R | 13.90 | 25.78 | 170.39 | 1.74 | 71.54 | 583.43 | 88.07 | 208.22 |
| 反序 H | 12.74 | 24.93 | 174.37 | 50.71 | 129.92 | 641.93 | 86.05 | 163.20 |

**冻结。** 十图中 H 的写者冻结 ioctl 中位 46.94 ms，R 和 W 分别为 1.67 和 1.83 ms。R 使用 H 的原制品，直接支持 RCU 等待是冻结主要开销的判断。VFS 冻结要依次阻止普通写、页故障和文件系统内部写入，写侧进入可能触发 RCU 宽限期。未插桩逐个核算内核调用。十图增量创建中位从 124.07 降到 71.48 和 60.13 ms，W 最慢 72.58 ms。H、R、W 十图 CPU 合计 35.41、34.69、33.67 秒，峰值内存中位约 760、760、758 MB。无法外推到 vCPU 更多或 RCU 读者更活跃的工作负载。

**恢复。** 同一写者在两次独立追踪里的元数据克隆从 10.30、10.04 ms 降到 1.47、1.43 ms。原先按字节读取文件、按小片段写入序列化结果。缓冲减少系统调用，目录发布和数据持久性边界不变。四次跟踪都进行了两次 vsock 连接尝试，连接段仍用约 18–21 ms。十图 H、R、W 写者完整恢复中位 172.86、170.85、156.08 ms，最大值 224.38、239.83、196.55 ms，按十图总体标准差 22.67、33.98、15.75 ms。W 的恢复请求中位比 H 少 14.65 ms。W 反序 mmap 的完整写者恢复 196.55 ms，其中请求 159.82 ms。诊断与成本图不同，无法断言每次长尾都来自磁盘或重连。没有通过删除重试、提前运行命令或弱化确认来缩短时延。

**冷启动。** H 两轮首图分别为 9.093 和 7.984 秒，R 为 2.678 和 8.611 秒，W 为 4.223 和 4.344 秒。对应 W 后续八次启动为 0.976–1.350 秒。H 正序第二图也有一次 8.572 秒，前面刚完成 A 准备与首图，不能从次数推出仅首次受影响。W 的总启动时间比 H 少 16.51 秒，占十图总差 18.31 秒的约 90%。W 两次首图首次采到 VMM 分别约在 0.81 和 0.91 秒，至启动请求返回仍需 2.89 和 2.97 秒，之后的 guest 准备只需 0.52 和 0.46 秒。

[准备成本](lifecycle/preparation.csv)中 W 每轮提交 10/10 层，调用在转换内分别耗时 380 和 391 ms。首次转换、首次零驻留核验、首次 START 三段相加，正序 H / R / W 为 46.89 / 46.52 / 37.73 秒，反序为 41.15 / 41.79 / 36.89 秒。这三段之间还有运行器与服务安装，合计仅用于检查转移。W 的首次转换本身未高于这两轮对照。无逐层物理写量证明，不据此预测换盘效果。

- 首次独立写图中，冷态检查窗口整盘写入 H 458.13 MiB、W 0.15 MiB，START 9.17 和 1.16 秒。读请求从发出至完成的 P95 分别为 17.48 和 0.21 ms。
- 再做同样开启加速 RCU 的顺读图。R / W 冷态检查窗口整盘写入 527.88 / 0.125 MiB，启动 8.57 / 4.42 秒。其中单次服务时间超过 5 ms 的读请求覆盖 7.57 / 3.48 秒，读排队总和仅 5.22 / 3.15 ms。W 少一次匹配的 insert，该条按零排队记，排队合计为可观察下限。W 在启动阶段仍有 282 次慢读，P95 15.50 ms。写者恢复期读在途并集从 143.36 变为 1.12 ms。设备发出后的服务延迟仍可见，证据不足以在控制器缓存、介质内部活动和同盘其他负载之间做出判断。

**性能保护。** [原 20 项检查](lifecycle/comparison.csv)中，W 相对 H 正反序均通过 14 项。两轮右分支顺读 7.16 → 9.15、4.92 → 8.38 ms，右分支 mmap 5.42 → 6.32、1.68 → 6.66 ms。写后来源连续段数也不同，不能单凭两次输出判定原因。随机右读 15.26 → 4.09、4.30 → 4.38 ms。连续与打乱写的完整窗口两轮均未超出 H 的门槛。首次保存后的间隙十图中位 85.84 → 85.82 ms，W 最慢 104.76 ms，未再出现超过 500 ms 的间隙。首次保存后仍执行全部校验，A 的核验范围更小。

正序 W 五图合计比 A 少 2.1%，相对 A 仅 10/20 项通过。写者完整恢复中位高 7.6%，双路恢复高 12.1%，顺读、映射读和连续写也有超限。无反序 A 样本，不把另一轮 W 与正序 A 当成配对。若继续优化，优先在读来源布局可比的情况下隔离缓冲、RCU 及磁盘的影响。只有能保留独立输入、零驻留和准备成本时，再试把层写回分散到逐层生成期间。对于恢复，先用同一窗口内的设备和连接时间线确认最慢子段，不跳过重试或提前解冻。

## 验证、复现与清理

使用[构建与开关](../../../evaluation/setup/README.md#冷启动和冻结)。按[上一批](PARENT.md#复现与取舍)在同次启动上准备独立绝对路径 `batch`、`K`、host.json 和 lock 两个固定输入，保留 60 GiB 空间门槛。下列是重新采样命令，诊断和正式计时分开。原批的早期 H 诊断、首轮 H / R gate 早于组合开关，正式计时七个 IDAX 和 A 批次按各自实际构建锁定。重新采样不得沿用原批成本数。

~~~bash
set -euo pipefail
life_stage() { sudo -n /usr/bin/python3 -Bu -m "improvements.standard-kvm.$1" "$batch" "$K" "${@:2}"; }
life_stage scripts.observe handoff-expedited-buffered handoff-buffered wake-expedited-buffered
life_stage tests.cold_disk handoff-buffered disk write random
life_stage tests.cold_disk wake-expedited-buffered disknew write random
life_stage scripts.tune_cost cold handoff-buffered,handoff-expedited-buffered,wake-expedited-buffered,A
life_stage scripts.tune_cost back wake-expedited-buffered,handoff-expedited-buffered,handoff-buffered
life_stage tests.cold_disk handoff-expedited-buffered preadrcu pread
life_stage tests.cold_disk wake-expedited-buffered preadwake pread
~~~

另两组时间线的临时驱动随原始私有回执归档于 `lock/probes.tgz`。在仓外权限 0700 目录提取其中的 `timeline.py`，保持可执行，仓库根运行 `sudo -n /usr/bin/python3 -Bu "$probe" "$batch" "$K" handoff-buffered timeline pread write`，再将末尾四项改为 `wake-expedited-buffered timelinenew pread write`。仅这两组显式加 trace_fork 并核验相应的环境变量和预算。验收复算对原批的构建和执行器摘要有绑定，输出目录需不存在。

~~~bash
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.lifecycle.recompute "$original" "$out"
~~~

- [机制核验](lifecycle/gates.csv)包括三组 gate 和三组 ept-held。验证父退出、版本隔离、旧根、后继恢复、1,024 页同帧共享和驱逐重读。跟踪的宿主私有调用与丢失均为 0。16 次独立准备，51 个运行单元全部通过，包括 6 张机制图、6 张磁盘诊断、4 张写者时间线和 35 张无上述跟踪的计时图。没有删除慢图。
- 独立服务构建的 Rust 定向测试通过 43 项，原 RAM 发布模块仍有未使用导入警告。`evaluation/run.sh test` 通过 17 项，`check` 核对五图和四片段。阶段及 workloads 其余测试 148 项通过，AgentSandboxBench 的准备、运行时和零驻留测试 15 项通过。两批各七张 CSV 从原回执逐字节复算。旧 PARENT 清单中十份已演进源码与上一批仓外 `lock/layout.tgz` 逐项吻合。另有五份索引和指引随本次更新，原清单保留历史摘要，不能直接校验现行工作树。
- 批次退出检查确认无强停和未释放快照、VM、挂载、打开文件、映射或本批 ublk。已清除运行层、缓存、重复夹具、临时构建和跟踪实例。保留约 38 MiB 私有回执、锁定输入及独立安装。1,109 项回执清单 SHA256 为 `ef96b6eca8e3c698f4c6402f48e6ec452820acef59afaa6667d344509f93585c`。未改宿主或已有计划。未测真实任务、断电恢复和其他宿主。
