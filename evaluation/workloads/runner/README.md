# 工作负载执行器

[命令](../../README.md) · [输入和策略](../README.md) · [保存与恢复的诊断](../../checkpoint/README.md)

采样、整图回放和短片段共用 [Engine](engine.py)。本目录承接原 `evaluation/rollout` 的现行代码。旧矩阵和另一套事件回放器已移除。

1. [host](host.py) 选择构建并准备或核验镜像。[run](run.py) 在线时接入[采样策略](../search.py)，回放时载入冻结图，按图中记录的命令、反馈摘要和等待驱动引擎。
2. [runtime](runtime.py) 通过 [AgentSandboxBench](../../AgentSandboxBench/README.md) 管理服务、VM 和快照句柄。[vm](vm/) 负责持久 shell、设备读回、DAX 来源和 RAM 链核验。
3. [decisions](decisions.py) 核对分叉和前缀复用。[metrics](metrics.py) 核对完整事件并提取切点。[audit](audit.py) 在清理前检查策略和回执。计量边界见[复算说明](../../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。

[逐波统计](waves.py)对齐 VM 事件与 cgroup 监控序列，在波次边界插值并切分内存积分。[保留根分析](retained.py)按波复核索引和来源范围。命令见[离线复算](../../checkpoint/README.md#离线复算)，批次顺序与配对规则见[五图核验](../../../improvements/agent-rollout/results/REPRODUCE.md)。

## 宿主私有来源接口

[专用构建](../../setup/README.md#宿主-kvm-接口实验)的 C 回放使用 [host_source](vm/host_source.py) 逐 VM 核对策略、KSM、绑定及预填进度。[`--standard-fast`](../../setup/README.md#标准-kvm-读与恢复优化) 还核对 `host-source.jsonl` 中的恢复策略与实际命中，以及 [guest 启动参数和模块读回](vm/damon.py)。

[恢复请求和持久 shell 重连](runtime.py)计入 `executable_ready_ns`。[FORK 事件](engine.py)还包括 RAM 后备、DAX 来源与驻留核验。首条工具在 FORK 结束后执行。独立诊断加 `--trace-fork`，用 `fork-timeline.jsonl` 分开查看存储创建、VMM 启动、快照装入、绑定、提示遍历、预填、解冻和 guest 就绪。正式计时保留 FORK 原边界，关闭追踪。[方法与复算](../../../improvements/standard-kvm/results/EVIDENCE.md#宿主接口)

仅在该追踪下，[RAM 核验](vm/ram.py)会在 shell 重连后读取 `ram_backing.restore_io`，记录读请求数、字节数、累计读毫秒、在途请求数和预读窗口。按设备代次 `diskseq` 核对，同代并发读者可能共享计数，不能跨分支累加，也不能用累计读毫秒代替恢复墙钟时间。

[Xarray 固定回放](../README.md#xarray-6992)在运行前验证两处切点和跨波释放关系，从原始 TSV 解析每条工具动作。Xarray 与 Ruff 的首波诊断同时指定 `--trace-fork --first-wave`。Xarray 在私有接口关闭时还可单独使用 `--trace-readers --first-wave` 检查四路实际需求与稳定页框。本轮标准 KVM 两图均显式使用 `--wait zero --cap 30.5`，保留 WAIT 事件与原图摘要，执行器不注入模型时延。校验快照发布、父退出、恢复、shell 重连、RAM 和来源的边界不变。

## 调整 A 的读取与回收策略

[常规配置](backends.py)中 A 的只读下层直接读默认关闭，DAMON 默认开启。[统一入口](../../run.sh) 创建的正式批次设置 `fair=true`，锁定各组的正文直接 I/O 和 DAMON。正式回放不接受旧矩阵的 `--a-direct-io` 或 `--a-damon` 参数。对照时检查实际构建和回执，不能将 A 的 Unsafe 记作断电安全。

## 版本回收的计量

[实验配置](../../README.md#版本回收)通过批次目标选择，运行时按 C 的配置白名单和实际设备、挂载、封层读回核验。[轻量观测](version_usage.py)在每个 VM 退出前读取设备计数，在波末按设备和 inode 合并快照内的正文、节点和托管 RAM。它只跟踪已知名字，无法单独排除删除后的引用。[布局诊断](../../checkpoint/lifecycle.py)另查进程、映射、发布前索引与迁移后读者。

## 标准 KVM 的 RAM 下层读法

[新构建](../../setup/README.md#同机读写与保存恢复)在 `target.json` 里仅接受可选的 `ram_lower=buffered`。无此字段沿用直接 I/O。私有启动器在服务启动时只更新本批 RAM 配置，核对路径、所有者、权限、原引擎和服务目录。启动后 [evidence](vm/evidence.py) 从已核验的 daemon 读回两项引擎，根盘需为 2，RAM 需为 2 或 0。根盘的 lower_direct_io 字段只描述根盘。实际恢复文件标志另在[独立诊断](../../../improvements/standard-kvm/tests/ram_fds.py)读取。report 和 combined 的 guest 计数随现有核验返回，包含继承和后台报告，跨分支不可相加。

[启动和布局候选](../../setup/README.md#冷启动和写入布局)沿用上述 RAM 选择和恢复预算。应用前核对 guest 模块、构建标志和实际差异。holes 还逐个核对服务传下的 ZERO 区间总长与 VMM 回报，冷启动不得设置。

[冷父读取实验](../../setup/README.md#父机首次交接)在 ready 与 exit 从当前 VMM 核对 `handoff_reads`。非冷机及 ready 时均要求全零，首批建议仅计入冷机退出记录，核验次数、字节、截断、失败与上限。建议失败时继续普通缺页，不能计作有效命中。此项不修改 RAM 交接协议。
