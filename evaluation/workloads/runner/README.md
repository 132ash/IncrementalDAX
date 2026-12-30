# 工作负载执行器

[test1-e2e](../../test1-e2e/README.md)由 [suite](../common/replay/suite.py) 调度。执行器按原图执行真实工具。[evidence](evidence.py)核验 VM 父链与物理操作，详细的页级核账见[诊断](../../checkpoint/rollout/OBSERVATIONS.md)。

[main-report](main_report.py) 对[主实验](../../docs/README.md#每组的五类指标)的已完成 A、S、C 回执逐组复算，按图摘要和事件核对输入，保留每次工具、保存和恢复耗时。内存和宿主文件缓存复用 [waves](waves.py) 的整图裁窗积分。报告按 `installation`、`build` 和图摘要区分历史批次。S/C 逐 VM 复核策略读回，核对计时结束后生成的 RAM 验证凭据。只有完整通过运行和清理核验的组生成原值。带 FAIL 回执的组进入失败表，C 统一记为 I。缺少缓存计数时相应字段留空。缺少回执、后置核验失败或监控窗口不全时复算报错，需在调度清单中保留该次尝试。

[命令](../../README.md) · [输入和策略](../README.md) · [保存与恢复的诊断](../../checkpoint/README.md)

由 Codex 分析真实轨迹后设计的 [三图](../SAMPLING.md#新三图共用轨迹)按 BPO → PaTR → TVCache 采集。执行器负责核对指定前缀和真实反馈，按冻结父链保存与恢复。当前自动调度仍按原协议执行，指定位置续采尚待接入。每图至少一波四路，单机 1 vCPU、4 GiB。PaTR 在同代自主操作全部结束后再做终验。TVCache 的三个父快照保留至同一末波的四条路径全部退出。[新批系统回放](../REPLAY.md#执行)只按冻结命令和预期反馈运行整图，S、D、I 各一次，无模型等待、页级诊断或独立后缀。

采样、整图回放和短片段共用 [Engine](engine.py)。本目录承接原 `evaluation/rollout` 的现行代码。旧矩阵和另一套事件回放器已移除。

1. [host](host.py) 选择构建并准备或核验镜像。[run](run.py) 为 `agent-*` 策略接入 [EPCC 工具决策](../../archive/workloads/agent.py)，历史在线任务使用[原采样器](../../archive/workloads/search.py)，受控任务使用[录制器](../../archive/workloads/record.py)。回放时载入冻结图，按图中记录的命令、反馈摘要和等待驱动引擎。
2. [runtime](runtime.py) 通过 [AgentSandboxBench](../../AgentSandboxBench/README.md) 管理服务、VM 和快照句柄。[vm](vm/) 负责持久 shell、设备读回、DAX 来源和 RAM 链核验。
3. [decisions](decisions.py) 核对分叉和前缀复用。[metrics](metrics.py) 核对完整事件并提取切点。[audit](audit.py) 在清理前检查策略和回执。计量边界见[复算说明](../../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。

[逐波统计](waves.py)对齐 VM 事件与 cgroup 监控序列，在波次边界插值并切分内存积分。[保留根分析](retained.py)按波复核索引和来源范围。命令见[离线复算](../../checkpoint/README.md#离线复算)，批次顺序与配对规则见[五图核验](../../../improvements/agent-rollout/results/ACCEPTANCE.md#复算五图)。

## EPCC 八任务的调度与核验

[策略表](policy.py)按完整图名区分三个图集。`evaluation/run.sh check` 离线核对各自的输入、图结构与已发布摘要。生成查看器时，使用 `view 输出路径` 并按下表选择图集。

| 图与示例 | 生成方式 | 查看选项 |
| --- | --- | --- |
| [八任务 24 图](../graphs/agent/)，`django-agent-patr` | `sample` 在上游 A 采样参数，`freeze` 后用 `catalog 目录 --agent` 建表 | `--agent` |
| [六任务受控 18 图](../graphs/explore/)，`sqlite-explore-bpo` | `record` 在 A 执行预设工具，`freeze` 后用 `catalog 目录` 建表 | 省略 |
| [早期 18 图](../graphs/digests.csv)，`xarray-bpo` | [原始采样、已有轨迹重新排程或受控录制](../../archive/workloads/README.md#历史图集) | `--legacy` |

[在线采样](../../docs/agent.md#重新采样)只在获得授权后执行。每个节点调用[宿主客户端](../common/sampling/agent_provider.py)选择一组参数。提示携带父链各次 TOOL 的参数、标准输出前 1,400 个字符，以及可用的得分。宿主按[数据工具](../../archive/workloads/tasks/agent.py)或[代码工具](../../archive/workloads/tasks/agent_code.py)的参数范围校验，再展开为固定命令送入当前 VM。工具调用前记录带请求标识的 WAIT，反馈与请求摘要分别保留。

[调度器](../../archive/workloads/explore.py)固定四次发布或源码查看与八个候选。BPO 的八路一次执行，TVCache 的两批各四路按既定请求查找命令和反馈前缀。PATR 每代两路，第二路等第一路提交参数后再请求模型，不能读取对方结果。两路评分后同分取第一路。前三代各保存一名胜者，下一代从其 VM 恢复。剪枝的三路和末代两路都执行产物摘要与终验。代码任务还核对补丁内容与行为检查记录，检查失败的候选仍计入轨迹。

核验分为三步。

1. [来源核账](../../../improvements/rollouts/controlled/llm/scripts/provenance.py)需要仓库外的原始采样图、服务回执和费用账本。根据父链反馈还原提示并核对请求摘要，逐条比对事件、反馈与冻结结果。
2. [冻结图检查](../../archive/workloads/agent.py)在公开图中核对每图 12 个独立请求的元数据、参数摘要和等待记录，按参数重建命令并验证波次、前缀和选胜。冻结图仅含反馈摘要，单凭公开图无法还原原始模型输入。
3. [性能回放](../../docs/agent.md#性能回放)不调用模型，使用 `--wait zero` 保留 WAIT 事件并跳过模型等待，实际执行命令和评分并核验反馈。[配对脚本](../../../improvements/rollouts/controlled/llm/scripts/matrix.py)将每图上限固定为 12 GiB，按下文的同构建设置比较 S 和 I。新 Xarray 图直接回放冻结命令。旧 TSV 导入、首波检查与 30.5 GiB 限定只用于历史 Xarray 图。

## 主实验的调度与核验

本节保留[六任务受控主实验](../../archive/workloads/README.md#主实验回放)的实现和计量口径。每个图名由任务名和 `explore-bpo`、`explore-tvcache` 或 `explore-patr` 组成。候选参数由程序生成。

[录制器](../../archive/workloads/explore.py)在 A 上调用 [任务模块](../tasks)。四次 `prepare(stage)` 各产生一批中间文件，`solve(stage, i)` 对已有版本分别执行两种候选。每一步都在实际 VM 的持久 shell 内运行。TVCache 对每个请求执行前缀查找，按累计工具时间选择淘汰对象。PATR 在同代两路完成 `score(stage, i)` 后比较实际整数得分。前三代各保存一路，另一路在屏障后执行 `artifact()` 和 `verify(stage, i)`。末代两路均终验。下一次发布从胜者的快照恢复。

录制和冻结后都重建命令、父子关系、保存与释放顺序、缓存命中和选择结果。评分命令输出一个十进制整数和换行，校验器根据该值与固定 shell 状态复算反馈摘要，防止只改名次重算图摘要。回放使用冻结的决策，按动作逐一核对退出状态与实测反馈。零等待不跳过评分、验证或检查点。

[主实验两轮回放](../../docs/replay.md)在同一 `standard-kvm-readahead` 构建上使用 `--guest 1x4096`、`--wait zero --cap 12`。S 只共享基础镜像，I 对应 `C --handoff indexed`。两臂均验证完整基础镜像的按需预读。用 `repeat` 复用各自已封存的后备，核对同臂文件身份与每次冷启动的零驻留。整图积分按 [waves.py](waves.py) 的线性插值方法裁到引擎计时窗口。原始监控积分保留边界外区间，`memory.peak` 是整个 cgroup 的高水位。

### 启动与 I/O 等待

启动记录在 `result.json` 的 `lifecycle` 中。`start_request_ns` 记录服务启动请求，`start_phases_ns.shell` 包含 `shell_phases_ns` 中的上传、启动、就绪握手三个子段，汇总时只算一次。持久 Shell 的 HTTP 监听器直接使用绑定端口，不查询 guest 主机名，原有网络隔离、令牌及 Bash 身份检查保留。

100 ms 轻监控在内核支持时记录本次 cgroup 的 `pressure_us.io` 和 `pressure_us.cpu`。在同一阶段内取相邻样本的 `some` 或 `full` 累计微秒差。缺失值保留为空，不能把 PSI 与 CPU 时间相加推算墙钟。读写总量仍取首末边界。详见[长尾诊断与复算](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#冷启动与工具长尾)。

### 首读构建与反馈校验

[首读实验](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)使用同一套索引交接开关。`standard-kvm-firstread` 启用批读和共享映射窗口实验，`standard-kvm-bulk` 只保留批读改动。当前 [readahead 构建](../../setup/README.md#基础镜像按需预读)保留 firstread 内核，替换 Firecracker。按构建标识和内核摘要区分回执。

[反馈比较](engine.py)仅在命令等于受控 Retail 四条发布命令之一、正常退出且标准输出未截断时，识别完整统计行之前的 DuckDB 终端进度条。统计行须包含阶段、表数、行数、字节数及完整 SHA-256，任何字段不同仍会停止回放。私有回执保存原始输出供独立复核。EPCC 版 Retail 在发布命令内关闭进度条。

## 回放规格和交接实验

[C4 四次发布示例](../../archive/workloads/README.md#c4-四次发布实验)在 `init` 时显式设置 `--guest 1x4096`。仅制备与回放可使用该规格，原冻结图输入、模型轨迹和缓存命中决策保持不变。按 request 的工作负载重新计算执行输入摘要，在每次启动与恢复读回 vCPU、内存和 DAMON 参数。跨臂配对还需核对执行输入摘要。

[索引交接实验](../../archive/workloads/README.md#按写入索引交接)用独立的 `standard-kvm-indexed`。在 buffered、expedited 的 C 上，`--handoff resident-discard` 使用 0/Y，`--handoff indexed-only` 使用 3/N，`--handoff indexed` 使用 3/Y，分别对应 `handoff_mode` 和 `discard_handoff`。无附加参数时 S、M、C 都应读回 0/N。旧逐页登记先查驻留再解析，位图先解析再在安装点检查旧页。两种路径的候选和驻留分母不同。[回执验证](audit.py)按父链核对开关、安装数和归还确认，[阶段复算](../../../improvements/standard-kvm/scripts/indexed_audit.py)分离诊断和计时，并保留未观测切点。

完整 wake 组合的 `replay … C --handoff journal` 设置 `handoff_mode=2`，`discard_handoff=N`。`--handoff discard` 再置 `discard_handoff=Y`。两者记录在 C 的回执和开关中，重复需新批次。[读回检查](audit.py)按父链核算安装、发送和确认，兄弟的累计计数不能相加。[独立诊断](vm/c4_residency.py)仅支持 C4 四次发布的 S/C，`--audit-release` 可与实验 C 的交接选择并用。

## 宿主私有来源接口

[专用构建](../../setup/README.md#宿主-kvm-接口实验)的 C 回放及同一 wake 构建下显式启用的 S、M 回放使用 [host_source](vm/host_source.py) 逐 VM 核对策略、KSM、绑定及预填进度。[`--standard-fast`](../../setup/README.md#标准-kvm-读与恢复优化) 还核对 `host-source.jsonl` 中的恢复策略与实际命中，以及 [guest 启动参数和模块读回](vm/damon.py)。

[恢复请求和持久 shell 重连](runtime.py)计入 `executable_ready_ns`。[FORK 事件](engine.py)还包括 RAM 后备、DAX 来源与驻留核验。首条工具在 FORK 结束后执行。独立诊断加 `--trace-fork`，用 `fork-timeline.jsonl` 分开查看存储创建、VMM 启动、快照装入、绑定、提示遍历、预填、解冻和 guest 就绪。正式计时保留 FORK 原边界，关闭追踪。[方法与复算](../../../improvements/standard-kvm/results/EVIDENCE.md#宿主接口)

仅在该追踪下，[RAM 核验](vm/ram.py)会在 shell 重连后读取 `ram_backing.restore_io`，记录读请求数、字节数、累计读毫秒、在途请求数和预读窗口。按设备代次 `diskseq` 核对，同代并发读者可能共享计数，不能跨分支累加，也不能用累计读毫秒代替恢复墙钟时间。

[Xarray 固定回放](../../archive/workloads/README.md#xarray-6992)在运行前验证两处切点和跨波释放关系，从原始 TSV 解析每条工具动作。Xarray 与 Ruff 的首波诊断同时指定 `--trace-fork --first-wave`。Xarray 在私有接口关闭时还可单独使用 `--trace-readers --first-wave` 检查四路实际需求与稳定页框。本轮标准 KVM 两图均显式使用 `--wait zero --cap 30.5`，保留 WAIT 事件与原图摘要，执行器不注入模型时延。校验快照发布、父退出、恢复、shell 重连、RAM 和来源的边界不变。

## 调整 A 的读取与回收策略

[常规配置](backends.py)中 A 的只读下层直接读默认关闭，DAMON 默认开启。[统一入口](../../run.sh) 创建的正式批次设置 `fair=true`，锁定各组的正文直接 I/O 和 DAMON。正式回放不接受旧矩阵的 `--a-direct-io` 或 `--a-damon` 参数。对照时检查实际构建和回执，不能将 A 的 Unsafe 记作断电安全。

## 版本回收的计量

[实验配置](../../archive/COMMANDS.md#版本回收)通过批次目标选择，运行时按 C 的配置白名单和实际设备、挂载、封层读回核验。[轻量观测](version_usage.py)在每个 VM 退出前读取设备计数，在波末按设备和 inode 合并快照内的正文、节点和托管 RAM。它只跟踪已知名字，无法单独排除删除后的引用。[布局诊断](../../checkpoint/lifecycle.py)另查进程、映射、发布前索引与迁移后读者。

## 标准 KVM 的 RAM 下层读法

[新构建](../../setup/README.md#同机读写与保存恢复)在 `target.json` 里仅接受可选的 `ram_lower=buffered`。无此字段沿用直接 I/O。私有启动器在服务启动时只更新本批 RAM 配置，核对路径、所有者、权限、原引擎和服务目录。启动后 [evidence](vm/evidence.py) 从已核验的 daemon 读回两项引擎，根盘需为 2，RAM 需为 2 或 0。根盘的 lower_direct_io 字段只描述根盘。实际恢复文件标志另在[独立诊断](../../../improvements/standard-kvm/tests/ram_fds.py)读取。report 和 combined 的 guest 计数随现有核验返回，包含继承和后台报告，跨分支不可相加。

[启动和布局候选](../../setup/README.md#冷启动和写入布局)沿用上述 RAM 选择和恢复预算。应用前核对 guest 模块、构建标志和实际差异。holes 还逐个核对服务传下的 ZERO 区间总长与 VMM 回报，冷启动不得设置。

[冷父读取实验](../../setup/README.md#父机首次交接)在 ready 与 exit 从当前 VMM 核对 `handoff_reads`。非冷机及 ready 时均要求全零，首批建议仅计入冷机退出记录，核验次数、字节、截断、失败与上限。建议失败时继续普通缺页，不能计作有效命中。此项不修改 RAM 交接协议。
