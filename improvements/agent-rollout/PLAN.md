# 真实 Agent rollout 测试方案

2026-12-22 · **待执行，仅制定测试方案** · [当前 IDAX 组合与小图复核](../standard-kvm/results/CURRENT.md) · [冻结任务](../../evaluation/workloads/README.md) · [统一入口](../../evaluation/README.md)

## 要回答的问题

当独立 VM 执行相同的工具命令、从相同保存点分叉，并产生等价反馈时，IDAX 相对 AgentENV 需要多少**整图时间、峰值内存和内存时间积分**？哪些波次和操作贡献了主要差异？节省内存的任务是否付出了额外的保存、恢复或写入成本？

以完整 rollout 图为比较单位。复用真实软件工程任务已经录制的工具调用、搜索决策、评分和分叉，实际在 VM 中执行命令。结论限定为固定轨迹的执行成本，无法反映模型在线探索质量。

## 真实任务初测范围

- **零模型等待。** AgentENV（A）和 IDAX（C）每次回放都显式传 `--wait zero`。不调用模型，不重采样或改图。跳过录制的 `WAIT` 和 TVCache 缓存轮次的等待，保留原图事件、命令、超时、退出码、失败探索、保存恢复和同步屏障。逐臂核对 `result.json` 的 `wait` 为 `zero`，缺失或不符的配对不计入比较。
- **只跑一轮，五张图每图每臂一次，最多 10 次整图回放。** Xarray 首对计入总数，验收通过后再按[执行顺序](#未来执行顺序)逐对运行 Django 和 Ruff。失败也占用次数，本轮不做反序复测、失败补跑或额外诊断回放。
- **只作初步观察。** 保留慢样本，报告实际尝试数、有效对数、失败和缺失原因。只有五对均有效时才汇总五图成本。单次差异不能证明稳定收益。

## 负载与分母

使用 [policy.py](../../evaluation/workloads/runner/policy.py) 的整组内存上限。**波宽**是每波安排并行执行的路径数。例如 `1/4/4` 表示共三波，依次安排 1、4、4 条路径。整图实际同时存活的 VM 数量峰值另记 `peak_live`。工具列只数 TOOL。保存数按 SNAPSHOT，恢复数按 FORK，同一父节点派生多个后继时逐个计数。

| 冻结图 | 重点观察 | 波宽 | 工具 | 启动 | 保存 | 恢复 | 上限 GiB |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| [Xarray BPO](../../evaluation/workloads/graphs/xarray-bpo.json) | #6992 两次分叉，索引修复与 pytest，观察并发恢复和首条命令完成时间 | 1/4/4 | 104 | 1 | 2 | 8 | 30.5 |
| [Django PATR](../../evaluation/workloads/graphs/django-patr.json) | #16819 索引迁移，四路冷起，按评分保留和剪枝 | 4/4/3/2 | 39 | 4 | 7 | 9 | 4 |
| [Django TVCache](../../evaluation/workloads/graphs/django-tvcache.json) | 同题跨批复用前缀，高并发、小预算，观察压力和重读 | 1/1/4/8/8 | 136 | 1 | 2 | 21 | 2.25 |
| [Ruff BPO](../../evaluation/workloads/graphs/ruff-bpo.json) | #7882 Rust 离线构建与多点分叉，观察大写入和同父恢复 | 1/1/1/1/1/8/4 | 90 | 1 | 4 | 16 | 30.5 |
| [Ruff PATR 长图](../../evaluation/workloads/graphs/ruff-patr-long.json) | 同题补回归用例，五代版本、评分和旧根释放 | 1/4/4/4/4/2 | 44 | 1 | 8 | 18 | 30.5 |
| **每臂完整一轮** | **3 个任务、5 张图、80 个 VM 生命周期** | **25 波** | **413** | **8** | **23** | **72** | 按图 |

执行前保存 `evaluation/run.sh check` 的完整图摘要及输入清单，锁定[图目录](../../evaluation/workloads/graphs/)内的版本。Xarray 还要核验原始 17 段 TSV 的行号及摘要。终态按图核对，Django 和 Ruff 分开记录 SCORE、VERIFY、ARTIFACT 和实际通过数。Xarray 有 7 份终态 diff，原测试在工具调用内，不补造 VERIFY。TVCache 的前缀命中不能当作文件页共享。

## 对照与运行条件

| 选择 | 上游 A | IDAX C |
| --- | --- | --- |
| 批次 | 普通 `init`，运行臂 `A` | `init … --standard-wake buffered --guest-expedited`，运行臂 `C` |
| 安装，相对 `IDAX_sandbox/build/` | `fair/upstream` | `standard-kvm-wake/integrated` |
| 参考构建 ID | `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b` | `83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33` |
| 根盘与恢复承诺 | 原生 Unsafe，持久刷盘保证未知 | 根盘 Direct I/O、Writeback，制备时核验 FLUSH。仅 RAM 快照下层使用 buffered |

- 在同一标准宿主、同次启动、同一文件系统上串行对照，遵循[环境和构建说明](../../evaluation/setup/README.md#冷启动和冻结)。核对实际 server、VMM、guest kernel、tools、镜像 manifest 与构建清单，保留完整摘要。重建若改变制品，先标明新版本并单独复核其机制和小图，不能并入旧版本配对。
- 参考宿主 `6.19.9+`，NUMA 0，CPU 8 至 54 之间的偶数核。每 VM 2 vCPU、8 GiB，整组 `memory.max` 按上表，`memory.swap.max=0`。记录启动标识、调频、THP、磁盘余量及同机干扰。禁 KSM、禁联网，保持 DAMON、空闲页报告、自然 guest 缓存与 light 监控。不开诊断、主动回收或额外开关。
- C 从制备到退出均要求 `host_source=off`、私有调用为零，核验 `standard_prefault=ahead`、最长段优先、每 VM 128 KiB 恢复预填上限、RAM 下层模式和 guest 加速 RCU 读回。实际任一开关与清单不符，该组不得计入比较。
- 镜像按任务、按臂分别提前制备，同任务的两张图可复用该臂不可变基底。每图新建服务、写层和 VM，逐文件驱逐后检查目标后备驻留为零。禁止复用活 VM、人工等盘、额外预热、插入同步或清空全机缓存。制备、冷态检查和服务收尾分别记录。只比较父 VM 退出后的同机恢复，不作断电持久性推论。

## 未来执行顺序

以下命令供执行阶段使用。仓库根运行，使用有足够空间的独立私有目录。分别检查本地三份固定镜像和回放所需文件已经就绪。先用 Xarray 完整一对核对反馈和资源释放，再接入 Django、Ruff。准备和回放均走同一个 [run.sh](../../evaluation/run.sh)，不使用 sample。

~~~bash
set -euo pipefail
umask 077
batch=$(mktemp -d /var/tmp/idax-rollout-XXXXXXXX)
runner="$PWD/evaluation/run.sh"
"$runner" test
"$runner" check > "$batch/graphs.txt"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)

prepare_task_pair() {
    local task=$1
    "$runner" init "$batch/$task-A"
    "$runner" init "$batch/$task-C" --standard-wake buffered --guest-expedited
    "${pin[@]}" "$runner" prepare "$batch/$task-A" A "$task"
    "${pin[@]}" "$runner" prepare "$batch/$task-C" C "$task"
}

replay_graph_pair() {
    local task=$1 graph=$2 cap=$3 arm
    shift 3
    for arm in "$@"; do
        "${pin[@]}" "$runner" replay "$batch/$task-$arm" "$graph" "$arm" --wait zero --cap "$cap"
    done
}

prepare_task_pair xarray
replay_graph_pair xarray xarray-bpo 30.5 A C
~~~

先完成下节的逐臂和跨臂审计。通过后按下列顺序逐对执行，每对完成后审核再继续。后续按任务释放本批不再需要的缓存，不能在两张同任务图之间重建基底。

~~~bash
prepare_task_pair django
replay_graph_pair django django-patr 4 C A
replay_graph_pair django django-tvcache 2.25 A C
prepare_task_pair ruff
replay_graph_pair ruff ruff-bpo 30.5 C A
replay_graph_pair ruff ruff-patr-long 30.5 A C
~~~

记录每对的实际先后顺序、宿主干扰和异常慢波。若这些因素可能改变判断，在对应结果旁注明不确定性，按[初测范围](#真实任务初测范围)结束。

## 逐图验收

读取每臂 `replay/<图名>/<臂>/result.json` 和同目录证据。先按[执行器](../../evaluation/workloads/runner/run.py)及[反馈检查](../../evaluation/workloads/runner/metrics.py)复核，再核对两臂图、镜像、预算、父子拓扑、工具动作、退出码、反馈摘要、终态与释放点。

1. 核对服务成功、准备缓存命中、无再转换、零驻留回执与运行 ID 一致。核对事件数量、同一路径的时序、保存点和快照 ID。Xarray 只允许[导入器](../../evaluation/workloads/tasks/xarray/legacy.py)事先锁定的多种反馈，逐处列出两个实际结果。
2. 核对父 VM 已退出后才恢复，兄弟写入互不污染，旧版本仍可读。沿用 RAM 世系、根代次、只读来源与 DAX 证据检查，按实际可观察范围报告。未采集同帧证据时不能由内存差反推共享页数。
3. 核对最后一波后快照和沙箱句柄为零，服务无强停，无本批进程、挂载、打开文件、映射或 ublk 残留。错读、错代、隔离或恢复语义退化、泄漏时停止扩展。OOM、超时、缺回执和反馈不符保留为失败，报告尝试数、有效对数和原因，不以单臂成功样本替代。
4. 先保存必要私有回执、清理证明和摘要，再释放本批运行层、缓存与临时导出。不得删除仍在使用的后备。仓库只保留脱敏表、必要复算说明和验收。

## 计量与报告

只用原有 light 监控和本轮回执离线复算。按图摘要、波次、分支和分支内动作序号对齐 A 与 C。同次运行内，用 `sandbox_id` 关联[启动和恢复记录](../../evaluation/workloads/runner/runtime.py)，恢复还要核对 `snapshot_id`。跨臂不用运行时 ID 或并发事件的完成顺序配对。

### 整图对照

每张图一行，列 A、C 原值、差值 `C − A` 和相对变化 `(C/A − 1) × 100%`。成本差为负表示下降。零分母保留原值，比例填「无」。一侧缺失的细项标明覆盖范围，不补零。

| 主指标 | 取值和边界 |
| --- | --- |
| 整图墙钟，秒 | [Engine.run](../../evaluation/workloads/runner/engine.py) 的 `elapsed_ns / 1e9`，含启动、工具、评分、校验、保存、恢复、退出、屏障和快照释放。制备、冷态检查和 `service_close_ns` 另列。原图等待字段只用于核对输入，不加回也不扣减 |
| 整组峰值，GiB | `memory_peak_bytes / 2^30`，来自服务 cgroup 的 `memory.peak`。同列预算、峰值占预算比例、`peak_live` 和 `peak_snapshots`。若监控开始时已达到最终峰值，注明峰值在回放前已出现。禁止累加各 VM 的 RSS |
| 内存积分与平均占用 | `memory_gib_seconds` 为监控窗口内 `memory.current` 的梯形积分。按 [metrics](../../evaluation/workloads/runner/metrics.py) 用积分除以整图秒数得到 `avg_gib`。结合墙钟和平均 GiB，判断积分变化来自运行时间还是占用变化，或两者共同作用 |

只有五对齐全且可比时，才报告各臂总墙钟、总 GiB·s、总积分除以总墙钟、最大单图峰值及对应图，另列各主指标逐图 C/A 的等权几何平均。缺图时只列有效子集及缺失原因，不外推五图结果。

### 每波耗时

按冻结图的路径归属划分波次。每波从最早的 START 或 FORK 开始，到下一波最早启动或恢复开始，末波止于整图 `elapsed_ns`。用事件相对时间戳将每波切成四个连续区间。

| 区间 | 起止边界 |
| --- | --- |
| 启动、恢复与任务执行 | 波开始至首次 SNAPSHOT 开始。无保存时到首次 RETIRE 开始。含工具、评分、剪枝和终验 |
| 保存 | 首次 SNAPSHOT 开始至首次 RETIRE 开始。无保存时记 0 |
| 退出 | 首次 RETIRE 开始至最后一个 RETIRE 结束 |
| 波间收尾 | 最后一个 RETIRE 结束至波结束，含驻留核验、旧根保留或释放及调度间隔 |

按纳秒核对首波前开销加各波四段之和等于整图墙钟。每波列波宽、各段耗时、保存和释放数、波末保留快照数，指出对整图差值影响最大的波和区间。RELEASE 按发生时间归入释放波，避免按旧分支名计回保存波。另列同波恢复跨度（最晚 FORK 结束减最早 FORK 开始）和最慢恢复分支。并发恢复可与其他分支的工具重叠，跨度和各事件耗时不再加到墙钟中。

### 启动、保存与恢复

从 `result.json` 的 `events` 及 [cuts 和 forks](../../evaluation/workloads/runner/metrics.py) 提取逐次毫秒数。每图同类事件给出样本数、P50、P95、最大值及所在波和分支。分位数用最近秩，少于 20 个样本时 P95 即最大值，仅描述本次图内事件。

| 观察点 | 拆分方法 |
| --- | --- |
| 启动 | 完整 START、`start_request_ns`、`start_prepare_ns` 和剩余时间。Django PATR 的四路启动另列最早开始至最晚完成的跨度 |
| 保存 | 按有无父快照分开，完整一轮每臂有 8 次初始 VM 保存、15 次恢复后保存。比较 `create_ns`、完整 SNAPSHOT、两者之差和本次新增 RAM 层大小 `ram_layers[-1].size`。层大小单列为制品字节，不与驻留内存相加 |
| 保存后的父 VM | 同分支 `RETIRE.start_ns − SNAPSHOT.end_ns`、完整 RETIRE 和其中的 `exit_ns` 分列。同波多次保存时，另列最后一次保存结束至首次退出开始的间隔，避免把等待其他分支误归给父 VM |
| 恢复 | 分列恢复请求 `restore_request_ns`、重连 `reconnect_ns`、含两者的 `executable_ready_ns`、完整 FORK 及 FORK 超出就绪时间的部分。按父快照、恢复深度和同波兄弟数定位慢分支 |
| 首条工具与后续动作 | `restore_to_first_ns` 从 FORK 开始计到首条 TOOL 返回，包含命令执行。并列首条 TOOL 自身耗时及根盘读写量。其余 TOOL、SCORE、VERIFY、ARTIFACT 分组列次数、耗时和退出码，标出两臂差值最大的同一动作 |

**每臂有 72 次恢复，只有 70 次能计到首条工具返回。** Ruff PATR 长图末波的 `g5r0` 和 `g5r1` 仅导出产物并终验。两者保留在 18 次 FORK 中，该图首条工具指标的分母为 16。

为解释保存差值，C 另从 [dax.capture](../../evaluation/workloads/runner/vm/dax_evidence.py) 读取冻结、预同步、冻结 ioctl、封层、交接用时和安装页数，从 `timing` 提取 RAM 扫描、导出、同步和发布耗时。只列已有字段。子阶段有嵌套或重叠，不能相加估算净收益，也不能用 A 缺少的字段计算加速比。

### 内存变化、压力与读写

用 [cgroup 监控](../../evaluation/AgentSandboxBench/scripts/host_sandbox_monitor.py) 的 `monitor/host-timeseries.jsonl` 对齐各波。从样本的 `monotonic_ns` 减去 `rollout_start_monotonic_ns`，记录首末样本相对图边界的偏差。保留默认约 100 ms 的定时采样及已有事件采样。

- **逐波内存。** 列样本数、`memory_current` 采样峰值及同一时刻 `memory_stat` 中的 `anon`、`file`、`kernel`。按相邻样本的实际时间差积分，在跨波边界处线性插值切分 GiB·s。首波前、图结束后另列，核对分段积分合计与监控总积分一致。缺少边界覆盖时不外推。波内无样本时不报采样峰值，不用累计 `memory.peak` 代替。缓存计费和采样间隔会影响观察，不能据此推算物理共享页数。
- **内存压力。** 按[回放期计数差](../../evaluation/AgentSandboxBench/scripts/host_density.py)列 `pressure` 的 `some_us`、`full_us`、`pgscan`、`pgsteal`、`workingset_refault_file` 和 `cg_events` 的 `max`、`oom`、`oom_kill`。结合 `major_faults` 观察低预算下是否出现回收和重读。
- **CPU 和 I/O。** 整组列 `host_total_cpu.usage_usec` 换算的 CPU 秒和 `io_delta` 的 `rbytes`、`wbytes` 换算的 MiB。逐动作以相同 `diskseq` 的 guest 根盘前后扇区差乘 512 得到字节数，分别汇总工具读写和全部动作读写。宿主块 I/O 和 guest 根盘计数分列，不能相加或直接相减推算缓存命中。

### 结果解读与交付

判断以正确性和整体成本为先。单项恢复慢约 10% 可以接受，仍列出绝对毫秒数及其对整图的影响。不沿用统一 5% 淘汰线。时间和内存方向不一致时分别报告，说明受影响任务和代价。启动长尾保留在整图与逐次表中，本阶段不单独优化启动。

将来完成后在本阶段 `results/ACCEPTANCE.md` 写明配置、样本、失败、对照、取舍与清理。至少附逐图、逐波、保存与恢复、资源和正确性核对表，关联完整图摘要、构建 ID、回执摘要和复算命令。
