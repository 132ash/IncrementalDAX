# 六个任务的端到端配对回放

[十八张冻结图](../archive/workloads/README.md#运行图) · [逐图汇总](../../improvements/rollouts/runtime/readiness/results/summary.csv) · [复测验收](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md) · [论文评测设计](README.md)

以下命令仅复现六任务受控基准。固定流程适合对比同一组读写的成本，后继访问哪些中间产物由脚本预定。当前实验先[采集真实工具轨迹](../workloads/SAMPLING.md#登记和在线采样)，再[锁定三图并回放](../workloads/REPLAY.md#先选对回放入口)。见[切换原因](../test1-e2e/README.md#为什么换成开放式采样)和[当前结果](../test1-e2e/ACCEPTANCE.md)。

本轮比较同一张分叉图在两种共享方式下的内存占用和工具时延。六个任务各跑 BPO、TVCache、PATR。每轮每图各执行一次 S 和 I，第二轮交换同图两臂的先后次序。两轮合计 36 对、72 次整图回放。使用冻结的受控工具流程，不访问在线模型。

| 报告名 | 回放参数 | 文件页共享 |
| --- | --- | --- |
| S，基础镜像共享 | `S` | 仅基础镜像走 DAX，增量正文走普通缓存。保留增量封层、父 RAM 写时复制和可继承的热页 |
| I，IDAX | `C --handoff indexed` | 另启增量 DAX、写入位图索引交接和旧缓存页定向归还 |

两臂使用同一 [readahead 构建](../setup/README.md#基础镜像按需预读)。只有完整的只读基础镜像映射启用宿主按需预读，逐台 VM 核验 `base_normal=1`、`base_failed=0`。共同保留标准 KVM、buffered RAM 下层、加速 RCU、持久刷盘、自然 guest 缓存和网络隔离。每 VM 1 vCPU、4096 MiB，整图 cgroup 上限 12 GiB，组内 swap 上限为零。逐台核验 VMM 未参与 KSM 合并，保留[宿主全局开关](../workloads/runner/vm/host_source.py)。每张图内的并发由冻结波次决定，主机上不同图和两臂串行。

## 一次制备

在仓库根目录使用 Bash。先核对[实验机环境](../setup/README.md)和本地 registry 中的[固定输入](../workloads/inputs.py)。本机绑定 NUMA 0 和 CPU 8 至 54 中的偶数核。批次目录位于工作区外，需能在同一挂载上建立硬链接。除镜像、运行层和回执外，预留运行器要求的 20 GiB 空间。

~~~bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
"$run" test
"$run" check
base=$(mktemp -d /var/tmp/idax-readiness-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
tasks=(c4 sqlite hf tokens retail maven)
cp IDAX_sandbox/build/standard-kvm-readahead/integrated/build-manifest.json "$base/manifest.json"
sudo -n "$run" init "$base/seed" --guest 1x4096 --standard-readahead buffered --guest-expedited
"${pin[@]}" "$run" prepare "$base/seed" SC "${tasks[@]}"
~~~

一次完成六个任务各自的 S、C 镜像制备，单列制备成本。等制备服务退出、宿主 I/O 恢复平稳后再开始计时。建图、编译、镜像转换和重型诊断均在回放之外完成。保留 `seed/prepared-caches` 至最后一轮结束。宿主重启、构建或输入有变时另建批次并重新制备。

## 两轮回放

沿用上述 shell 和绝对路径。`base` 指向同时包含 `seed/` 与 `manifest.json` 的父目录。[整轮脚本](../../improvements/rollouts/runtime/readiness/scripts/run.py)核对构建和 12 份制备记录，按轮调用 `repeat` 创建新批次，绑定 CPU 和 NUMA，使用 `--wait zero --cap 12` 逐图回放。第一轮交错任务、策略和两臂顺序，第二轮将完整序列反转。

~~~bash
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.run "$base" r1
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.run "$base" r2
~~~

每轮开始前自动等待 5 个连续的平稳采样间隔，每次约 1 秒。要求宿主 CPU、I/O、内存的 PSI `some` 分别不超过 2%、1%、1%，后备所在物理盘每秒读写合计不超过 8192 个扇区且采样时没有在途请求。最多检查 180 个间隔，还须确认没有其他 ASB 服务。宿主样本、制备清单和执行顺序保存在每轮的 `ready.json`。图间不插入等待。

两轮复用同臂的封存镜像文件，分别使用新的服务、运行层、VM、cgroup 和结果目录。每次在计时前核对镜像身份及 FLUSH 证据。[冷态检查](../AgentSandboxBench/scripts/zero_residency.py)仅针对本次后备清单逐文件执行 `fsync`、`POSIX_FADV_DONTNEED` 和 `mincore` 核验，包含内核和工具盘。检查通过时初始驻留为零。图内禁止全局清缓存、额外预热、同步、延时和页跟踪。手动复核单图见[反序示例](../archive/workloads/README.md#重复冷启动)。

## 指标与核账

按轮次、图摘要和实际输入摘要配对。回执在批次的 `replay/图名/S/` 和 `replay/图名/C/`。核对镜像、构建、运行开关、动作反馈、评分和终验、父退出、快照释放与清理。遇到错读、混代、泄漏或隔离异常应保留证据并停止放大。保留失败分母和长尾，按图列出各轮原值，分开报告 S、I 和配对变化。

| 指标 | 统计窗口和分母 |
| --- | --- |
| 整图墙钟 | 从 `rollout_start_monotonic_ns` 起取 `elapsed_ns`，覆盖 VM 启动、恢复、执行、评分、校验、保存、退出和释放。不合计重叠分支时间 |
| 峰值 | 取整个服务 cgroup 的 `memory.peak`，覆盖 VMM、服务与存储进程。内核高水位可能包含计时前活动，不能用 100 ms 样本最大值代替 |
| 内存积分与平均驻留 | 按实际单调时间对 `memory.current` 样本做[线性插值](../workloads/runner/waves.py)，在整图起止处切分梯形，窗口内积分得 GiB·s，除以整图秒数得 GiB。原始 `memory_gib_seconds` 含边界外的采样区间，[通用指标](../workloads/runner/metrics.py)的 `gib_s` 与 `avg_gib` 也用原始积分，复算时单独核对 |
| 工具时延 | 12 次 TOOL 分为 4 次串行发布和 8 次候选求解。每次计入调度、I/O 计数读取、持久 shell RPC、执行和反馈核对。终验、评分和产物摘要各自计时。单图按最近秩求 P50、P95，在 8、11 或 12 个样本上 P95 等于最大值 |
| 恢复至首反馈 | `restore_to_first_ns` 从 FORK 发起至首条工具返回。11 次恢复包括 3 次继续发布和 8 次候选求解。TVCache 复用前缀步数另计 |
| 保存与退出 | `snapshot_sum_ms`、`parent_exit_sum_ms` 和 `fork_sum_ms` 分别累计完整保存、保存分支的退出和恢复。创建调用 `create_ms` 位于保存之内，`handoff_ms` 位于创建调用之内。重叠时间不相加 |
| 读放大和等待 | `read_ios` 和 `read_mib` 取监测首末 cgroup `io.stat` 全部设备行的合计差值。分层设备可能重复计量，只能在同一拓扑比较。CPU、I/O 压力和读写量覆盖整个监测窗。压力与工具墙钟可重叠。阶段压力只取起止均在该阶段内的相邻样本 |

两轮用于检查顺序偏差和方向一致性。同一后备上的重复、同图的工具调用和兄弟分支均不能当作独立部署样本。S 是同栈对照，外部 TrEnv-X 需另测恢复语义和成本。上游 AgentENV 的[五图初测](../../improvements/agent-rollout/results/ACCEPTANCE.md)、[首读实验](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)和[长尾诊断](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#冷启动与工具长尾)各有独立配置和分母。饱和吞吐、部署密度与长程回收另测。

## 复算与异常复核

从私有回执[复算](../../improvements/rollouts/runtime/readiness/scripts/audit.py)，输出目录须不存在。按本轮同图算 `100 × (I/S − 1)`，负数表示下降。逐图汇总取两轮百分比中位数，另列两轮原值。策略、任务及整体汇总取相应全部配对比值的等权几何平均后转百分比。所有统计先计算后舍入。

~~~bash
mod=improvements.rollouts.runtime.readiness.scripts
sudo -n /usr/bin/python3 -EB -m "$mod.audit" "$base" "$base/main"
sudo -n cat "$base/main/flagged.csv"
~~~

本次在查看初步结果后制定了排查条件。任一臂启动超过 3 秒，峰值降幅任一轮低于 10% 或两轮相差超过 5 个百分点，以及整图、全部工具均值、候选均值中任一指标一轮回退超过 10% 或两轮都超过 5%，均进入复核。这些条件只用于定位问题，所有原始样本仍计入主表。若无命中，省略复核。命中时使用原制备镜像另建两个独立批次，每批开始前要求连续 20 个平稳间隔，检查宿主更长时间平稳后偏差是否重现。第一批按任务表顺序先 S 后 I，第二批反转完整顺序。构建、切点、命令、零驻留核验和计时方式均不变。

~~~bash
sudo -n /usr/bin/python3 -EB -m "$mod.recheck" "$base"
sudo -n /usr/bin/python3 -EB -m "$mod.audit" "$base" "$base/full" --recheck
~~~

这两批仍把图的位置与臂的顺序绑定在一起。发现首图偏慢时，固定图的位置，另做两批只交换 S 和 I 的对照。此次两张复核图各有四对，每个系统在第 1 至第 4 个位置各出现一次。完整复算写入新目录。

~~~bash
sudo -n /usr/bin/python3 -EB -m "$mod.recheck" "$base" --cross
sudo -n /usr/bin/python3 -EB -m "$mod.audit" "$base" "$base/position" --recheck --cross
~~~

主表为 `runs.csv`、`pairs.csv`、`summary.csv` 和 `aggregate.csv`。复核数据单列在 `rechecks.csv`、`recheck_pairs.csv`。完整审计的 `host.csv` 与 `phases.csv` 按 `round` 区分主表和复核。另保留制备表、构建和图摘要、回执及清理证据。确认服务、VM、句柄、挂载、打开文件和共享后备均无引用后再释放本批运行目录与制备文件。保留回执即可离线复算。

查看仓库已发布的主表无需权限或 VM。在仓库根目录执行以下命令，打开输出的本地网页即可按任务、策略、指标和两轮变化方向筛选。

~~~bash
out=$(mktemp -d)
/usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.view improvements/rollouts/runtime/readiness/results "$out/replay.html"
echo "$out/replay.html"
~~~
