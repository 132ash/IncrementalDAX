# 真实 Agent rollout 测试方案

2026-12-22 · **待执行，仅制定测试方案** · [当前 IDAX 组合与小图复核](../standard-kvm/results/CURRENT.md) · [冻结任务](../../evaluation/workloads/README.md) · [统一入口](../../evaluation/README.md)

## 要回答的问题

当独立 VM 执行相同的工具命令、从相同保存点分叉，并产生等价反馈时，IDAX 相对 AgentENV 需要多少**整图时间、峰值内存和内存时间积分**？在哪些任务上，版本共享带来的节省足以抵消保存、恢复和写入的额外工作？

以完整 rollout 图为比较单位。复用真实软件工程任务已经录制的工具调用、搜索决策、评分和分叉，实际在 VM 中执行命令。选择 `--wait zero`，跳过模型思考等待，保留命令、超时、退出码、失败探索和屏障。不在线请求模型，不重采样或改图。结论限定为固定轨迹的执行成本，无法反映模型在线探索质量。

## 负载与分母

使用 [policy.py](../../evaluation/workloads/runner/policy.py) 的整组内存上限。波宽为各波同时安排的路径数，实际并发另记 `peak_live`。工具列只数 TOOL。保存数按 SNAPSHOT，恢复数按 FORK，同一父节点派生多个后继时逐个计数。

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

首轮每图一对，整组 10 个计时单元。单轮只作观察。若先后顺序、宿主干扰或个别慢波足以改变结论，另建批次，对受影响的图反转制备和回放次序，保留首轮及复核轮。不因慢而删样，不以重复试验追求正收益。诊断另批运行，不能把诊断时间并入正式结果。

## 逐图验收

读取每臂 `replay/<图名>/<臂>/result.json` 和同目录证据。先按[执行器](../../evaluation/workloads/runner/run.py)及[反馈检查](../../evaluation/workloads/runner/metrics.py)复核，再核对两臂图、镜像、预算、父子拓扑、工具动作、退出码、反馈摘要、终态与释放点。

1. 核对服务成功、准备缓存命中、无再转换、零驻留回执与运行 ID 一致。核对事件数量、同一路径的时序、保存点和快照 ID。Xarray 只允许[导入器](../../evaluation/workloads/xarray.py)事先锁定的多种反馈，逐处列出两个实际结果。
2. 核对父 VM 已退出后才恢复，兄弟写入互不污染，旧版本仍可读。沿用 RAM 世系、根代次、只读来源与 DAX 证据检查，按实际可观察范围报告。未采集同帧证据时不能由内存差反推共享页数。
3. 核对最后一波后快照和沙箱句柄为零，服务无强停，无本批进程、挂载、打开文件、映射或 ublk 残留。错读、错代、隔离或恢复语义退化、泄漏时停止扩展。OOM、超时、缺回执和反馈不符保留为失败，报告尝试数、有效对数和原因，不以单臂成功样本替代。
4. 先保存必要私有回执、清理证明和摘要，再释放本批运行层、缓存与临时导出。不得删除仍在使用的后备。仓库只保留脱敏表、必要复算说明和验收。

## 计量与报告

统一使用 [Engine.run](../../evaluation/workloads/runner/engine.py)、[metrics](../../evaluation/workloads/runner/metrics.py) 和 [cgroup 监控](../../evaluation/AgentSandboxBench/scripts/host_sandbox_monitor.py) 的定义。

| 指标 | 取值和解读 |
| --- | --- |
| 整图墙钟，秒 | `elapsed_ns / 1e9`。从运行器开始回放至所有路径结束、快照释放且无存活 VM。含 START、工具、评分、校验、保存、恢复、退出和屏障。单列 START 及 `service_close_ns`，不把并发启动的时长之和从整图扣除 |
| 交互与快照，毫秒 | 分列完整 FORK、首保存与后续保存的 `create_ns`、完整 SNAPSHOT、`restore_to_first_ns`。最后一项从恢复开始到该后继首条 TOOL 返回，含命令本身。仅统计实际有首条工具的后继，列分母、中位和最近秩 P95。逐波恢复跨度取最晚 FORK 结束减最早 FORK 开始，不能把并发时长相加当作墙钟 |
| 整组峰值，GiB | `memory_peak_bytes / 2^30`，读取服务 cgroup 的 `memory.peak`。同列组预算、实际存活 VM 峰值、在手快照峰值及 OOM 事件。禁止累加各 VM 的 RSS 或各图峰值 |
| 内存积分，GiB·s | `memory_gib_seconds`，由相邻 `memory.current` 样本按时间梯形积分。平均 GiB 沿用 `metrics.avg_gib`，即积分除以整图秒数。记录监控起止相对图边界的差距。cgroup 计费受文件缓存归属影响，无法直接等同物理去重收益 |
| 辅助成本 | 列宿主 CPU 秒、块读写量、主缺页、内存压力、回收与限额命中。必要时单列冻结 ioctl、保存后至父退出开始的间隔。保存阶段可能重叠，不能累加子段估算净收益 |

每图并排列 A 与 C 的原值、绝对差和 `C/A − 1` 百分比，负值表示成本下降。零分母或不适用项填「无」，保留原值。逐对保留原始结果，完整一轮每图只计一次。五图齐全且可比时报告各臂总墙钟、总 GiB·s、总积分除以总墙钟及最大单图峰值，同时列等权逐图比值的几何平均。局部反序复核另列，不改变各图权重。缺图时只给有效子集和缺失原因。

判断以正确性和整体成本为先。单项恢复慢约 10% 可以接受，仍列出绝对毫秒数及其对整图的影响。不沿用统一 5% 淘汰线。时间和内存方向不一致时分别报告，说明受影响任务和代价。启动长尾保留在整图与逐次表中，本阶段不单独优化启动。

将来完成后在本阶段 `results/ACCEPTANCE.md` 写明配置、样本、失败、对照、取舍与清理。至少附逐图、逐波、资源和正确性核对表，关联完整图摘要、构建 ID、回执摘要和复算命令。
