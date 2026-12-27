# 真实 Agent 回放的核验与复算

[阶段验收](ACCEPTANCE.md) · [原计划](../PLAN.md) · [逐臂审计](../scripts/audit.py) · [制表](../scripts/report.py) · [通用逐波统计](../../../evaluation/workloads/runner/waves.py)

## 从公开表复算

在仓库根运行。两个入口均不连接服务、不启动 VM。第一条命令核对逐波墙钟和分段积分，给出整轮汇总、等权几何平均和各时间区间的差额。第二条检查波次拆分、曲线及插值边界、缺图保护和表中分母。

~~~bash
/usr/bin/python3 -B -m improvements.agent-rollout.scripts.summary
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/agent-rollout/tests evaluation/workloads/tests/test_waves.py
~~~

[耗时拆分](ACCEPTANCE.md#差异来自哪里)使用 [waves.csv](tables/waves.csv)。每波的 `start_span_ms` 和 `fork_span_ms` 恰有一项非空，表示首个同类事件开始至最后一个完成的跨度。将跨度还原到纳秒，从 `task_ns` 中扣除一次得到 `after_launch`。按臂加总首波前的 `begin_ns`、各波的两个执行区间及 `save_ns`、`exit_ns`、`tail_ns`。制备敏感性对照另加 [boundaries.csv](tables/boundaries.csv) 各任务首次出现的 `task_prepare_ns`，同臂每任务只计一次。

Ruff 长图按 `source=restored` 合计 [saves.csv](tables/saves.csv) 的 `ram_B`，按第 2 至 5 波合计保存区间。Ruff BPO 第 6 波在 [actions.csv](tables/actions.csv) 中按臂合计全波读字节。分支工具用时只计 `trunk1-s1` 的 FIRST_TOOL 和 TOOL。最后完成的分支在私有回执中按该波最后一个动作的 `end_ns` 确认。

## 从私有回执复算

用本轮已封存的批次根目录设置 `batch`。单独复核一对可只执行第一条。第二条要求全部五对都通过，在全新目录输出脱敏表。不要将原始反馈、设备路径、地址、服务身份或其他私有文件放入仓库。

~~~bash
/usr/bin/python3 -B -m improvements.agent-rollout.scripts.audit "$batch" django-tvcache
out=$(mktemp -d)/tables
/usr/bin/python3 -B -m improvements.agent-rollout.scripts.report "$batch" "$out"
diff -ru improvements/agent-rollout/results/tables "$out"
~~~

私有回执来自[统一入口](../../../evaluation/run.sh)和本次批次外层记录。每个 `<任务>-<臂>` 目录含 `target.json`、制备时单独留存的 `prep/` 和 `replay/<图>/<臂>/`。保留原有 `result.json`、`feedback.jsonl`、`monitor/`、缓存清单、逐文件冷态检查，以及 C 的 `host-source.jsonl` 和 `ram-verified.json`。服务终止后提取身份和清理回执，生成 `conversion.json` 和 `receipts.sha256`。批次根保留入口检查、原始图和输入文件摘要、TSV 审计、两份构建清单、三份镜像清单、各命令前后宿主记录、退出码和清理证明。复算不再依赖已删除的运行层。

- **输入与动作**　[图文件和 TSV](tables/inputs.csv)按原始文件字节计算 SHA-256。[回执](tables/receipts.csv)中的图 ID 来自去掉 digest 字段后的规范编码。按图、波、分支、分支内从零开始的动作序号对齐。序号保留 WAIT。核对原命令和原始返回值经[同一归一化](../../../evaluation/workloads/runner/engine.py)所得反馈摘要，计入失败探索。[三处多值命令](tables/probes.csv)各自检查退出码与对应摘要。
- **构建与环境**　[安装摘要](tables/builds.csv)涵盖构建清单和实际制品。在线阶段执行器从进程、Firecracker 配置、guest、磁盘及宿主设备读回，离线重新核验环境、RCU、RAM、DAX、父退出、兄弟隔离与释放。[正确性表](tables/correctness.csv)按臂给出事件、评分和终验分母。C 的 `private_calls` 来自设备自报计数，未额外挂载跟踪探针。A 没有同类接口。
- **制备与收尾**　[边界表](tables/boundaries.csv)的 `task_prepare_ns` 来自制备清单，同任务同臂只计一次。另列缓存查找、逐文件零驻留、首波前开销和服务关闭时间。制备后校验缓存文件及运行时安装，核对服务日志中转换标记次数。C 还核对原生基底目录记录，统一运行路径并排除重写的配置文件身份。A 无 `service_close_ns`，留空。[宿主记录](tables/host.csv)的时间与可用空间取自命令两端，压力是这段时间全机计数之差，包含本批活动。
- **墙钟与资源**　[整图](tables/graphs.csv)列原值、C 减 A 和相对 A 的百分比。平均 GiB 是监控积分除以整图秒数。整组峰值用累计 `memory.peak`。[逐波内存](tables/memory.csv)按样本相对时间分配，左闭右开，pre、post 各列一行。相邻样本跨界时线性插值，`covered_ns` 只计监控实际覆盖，空窗不填峰值。anon、file、kernel 取自采样峰值的同一时刻。[资源](tables/resources.csv)的 first_ns、last_minus_end_ns 分别以图开始、结束为原点。压力和限额命中取回放期差值。major 为组内 major fault 数，cap_hits 为 memory.events 的 max。宿主 I/O 与 guest 根盘计数各自汇总，guest 只取动作两端同代次的扇区增量。
- **并发与延时**　[逐波](tables/waves.csv)用下波最早启动或恢复划界，收尾含当波实际释放。首波前时间加 task、save、exit、tail 四段按纳秒闭合。表中保留恢复跨度、最慢恢复分支及末次保存至首次退出间隔。[启动](tables/starts.csv)、[保存与父退出](tables/saves.csv)、[恢复与首工具](tables/restores.csv)按本次 sandbox ID 关联生命周期，恢复再核对 snapshot ID。同父路数含本路。rest 是完整外层耗时减已列的内层请求和准备、创建或就绪时间。首工具从 FORK 开始计至首条 TOOL 返回。末波只做产物和终验的两条路径保留空值。[C 保存细项](tables/capture.csv)中冻结、预同步、ioctl、发布等有嵌套。各并发事件和子阶段均不能叠加为墙钟。
- **分布与动作**　[逐次动作](tables/actions.csv)保留耗时、退出码和根盘字节数。FIRST_TOOL 仅含恢复后的首个 TOOL，TOOL 为其余工具。[分组](tables/groups.csv)中退出码按「码 × 次数」记，列出绝对差最大的动作及其带符号差值。[分布](tables/distribution.csv)按图、臂、类型取最近秩，P95 在少于 20 个事件时即最大值。最大值并列时列第一处。ms 表示毫秒，B 表示字节，GiB 与 MiB 采用二进制。CSV 浮点数保留至多六位小数，分段核账在舍入前进行。

## 重绘内存曲线

在同一仓库根设置上文的 `batch`，使用安装了 Matplotlib 的 Python。下面的[绘图脚本](../scripts/memory_plots.py)复核五对回执，逐臂比对 [result 和监控序列摘要](tables/receipts.csv)，在新的目录生成五幅 PNG。公开的逐波汇总无法还原每个采样点。

~~~bash
scratch=$(mktemp -d)
MPLBACKEND=Agg MPLCONFIGDIR="$scratch/mpl" /usr/bin/python3 -B -m improvements.agent-rollout.scripts.memory_plots "$batch" "$scratch/figures"
for name in ruff-patr-long ruff-bpo django-patr django-tvcache xarray-bpo; do
    git show "ba5f5826:improvements/agent-rollout/results/figures/$name.png" | cmp - "$scratch/figures/$name.png"
done
~~~

每臂取 `monitor/host-timeseries.jsonl` 的 `memory_current` 字节数除以 2³⁰，以 `rollout_start_monotonic_ns` 为时间零点。仅在起点与 `elapsed_ns` 终点处线性插值，中间保留全部采样点。折线不覆盖计时窗外的两端样本，表中积分仍按原监控窗口复算。波号使用回执中的事件边界。紫色标记落在相邻样本间 `memory_stat.pgscan` 增长的后一个采样点，无法给出精确的扫描起止时刻。更换 Matplotlib 或字体版本可能改变图片字节。
