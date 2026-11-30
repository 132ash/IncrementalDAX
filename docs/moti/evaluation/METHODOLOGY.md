# 测量、统计与复现协议

本协议用于后续实验。已有数据保留原始范围和版本，不通过改名升级为符合新协议的测量。

## 1. 实验平台

### 已有环境与正式结果的区别

当前 [配置记录](../../incremental-dax/performance/CONFIGURATIONS.md) 为 Xeon Platinum 8562Y+、128 逻辑 CPU、约 503 GiB RAM、swap=0；存储记录是 PERC H755 Front / LVM / ext4，`ROTA=0`。不能据此将介质写成已核实的 NVMe。

现有可控测试使用 24 vCPU / 24 GiB 的 L1 和每台 4 vCPU / 3 GiB 的 L2，四实例有固定 CPU 分区。这适合机制回归，但新应用不能全部塞进该配置：外部轨迹原先大多给 8 GiB、CompCert 给 32 GiB；当前分支运行器还硬编码三个 child。

建议平台分两级：

| 平台 | 用途 | 报告要求 |
| --- | --- | --- |
| 当前隔离 L1→L2 | 迭代、诊断、故障注入和已有结果复核 | PFN 是 L1 视角物理页，不等同 L0 整机占用；嵌套 EPT/调度成本明确列出 |
| 物理宿主直接运行被测 VM | 正文应用、容量、压力、外部系统比较 | 所需宿主补丁验证后使用；完整 CPU/NUMA/存储记录。若最终仍用嵌套环境，限定结论并提供可行的非嵌套交叉检查 |

新主套件建议每 VM 4 vCPU、普通任务 8 GiB、CompCert 32 GiB，作为初始可行配置；同一任务的所有系统一致。pilot 后只能根据正确性/资源需求统一修订，不能给不同系统不同 RAM。扩大 N 前检查实际可用 CPU、内存、磁盘与快照空间，不能假设当前 24 GiB L1 能完成全部规模。

每次记录：CPU 型号/拓扑、SMT、NUMA 放置、频率策略、主机背景负载、kernel/QEMU/backend/guest 版本、页大小/THP、KSM、RAM CoW、balloon/DAMON/free-page-reporting、文件系统/挂载、存储层和设备缓存、ublk 队列/缓冲、Direct I/O 实际标志。KASAN/lockdep 用于独立功能测试。

### 公共镜像与训练

O/NB/B/I 的内容与布局相同，允许只读来源在**同一实验部署内**共享同一 inode。不同样本使用隔离 runtime；避免上个样本持有来源页或快照影响下一样本。预生成清单的离线发现、FIEMAP、编译、核验和布局变换成本单列。

主参数在 development 任务上确定后冻结。新任务先用自然布局、未知 suffix；若采用按镜像的训练范围，只能来自另一次预定义初始化/训练前缀，记录训练耗时并保留无训练对照。未来分支、最终测试访问和正确答案不能成为主方案预热依据。已知完整 suffix 的方案只能标为 oracle。

## 2. 三个状态合约

| 合约 | 保存内容 | 合法比较 |
| --- | --- | --- |
| FS-state | 指定挂载的文件字节、目录、元数据与持久版本 | 无需存活进程或已明确 quiesce 的工具边界 |
| Process-state | FS-state 加 managed process tree、cwd/env/FD/mmap/匿名内存等约定状态 | DeltaBox 等进程级实现与支持相同应用状态的方案；隔离粒度另列 |
| VM-state | FS-state 加完整 guest RAM、CPU、设备及必要控制器状态 | IDAX full save/restore、原生 VM 快照系统 |

业务语义的共同子集可以比较作业结果，但不能暗示三种合约等价。外部网络连接与远端副作用不由本地文件快照自动回滚；相应工具使用固定响应或明确的代理/重连合约，并在所有系统上保持一致。

## 3. 时间边界

使用 host 单调时钟对 controller 事件计时；guest 内部动作另外记录，通过带误差的 clock anchor 对齐，不能直接相减未经对齐的 guest/host 时间。

| 指标 | 起止定义 |
| --- | --- |
| `T_prepare` | 一次输入/清单/训练准备的开始到可复用产物就绪；分别报告 I/O、CPU 和空间 |
| `T_start` | 创建请求到环境可接受第一条工具；包含清单读取、VM/backend 启动和必要初始化 |
| `T_first_tool` | 同创建请求到第一条工具完成，暴露 lazy 初始化的延迟转移 |
| `T_tool_guest` | guest 命令真正开始到退出；后台启动只代表 launch |
| `T_tool_request` | controller 提交工具到收到结果；包括排队、RPC 和必要准备 |
| `T_fs_checkpoint` | checkpoint 请求到文件状态承诺完成；另列 freeze→thaw 和来源退休 |
| `T_snapshot_durable` | 保存请求到文件、RAM/device、清单、根盘及提交元数据达到声明的持久边界 |
| `T_fanout_ready` | 分支请求到所有指定执行者都可运行；同时报告逐 child ready、首个与最慢 child |
| `T_restore` | 从已存在切点请求恢复到可运行；区别热 holder、已保存文件和冷存储恢复 |
| `T_suffix` | 所有指定 suffix 的执行窗口到最后一个完成；直接测墙钟 |
| `T_job` | 首次创建请求到所有逻辑输出/必要 verifier 完成；另列后续快照释放和 cleanup |
| `T_residence` | 从首次相关分配到最后一个保留切点/实例/后台任务释放；用于资源积分 |

已有保存、恢复、准备可能重叠，阶段时长相加不能替代整体墙钟。按每个原始样本做闭合审计，再计算汇总；不要求若干阶段的中位数相加等于总时间中位数。

checkpoint 与推理重叠时同时报告请求返回、实际完成和下一工具阻塞。`max(0, T_prepare − T_inference)` 只是没有资源竞争且依赖允许重叠时的预算估计；主端到端结果需要实际同时运行。delay 注入与实际模型推理分别标注。后台准备即使被推理时间遮住，CPU、I/O 和内存仍计入。

普通 checkpoint、最终 fanout checkpoint、从已有快照 clone 三种操作分开编号。不要重复计算最终工具后的普通 checkpoint 再加另一次等价封层；controller 本身要求两次时则如实记录。

## 4. 内存与成本

### 4.1 唯一物理内存与连续曲线

核心机制证据为宿主 PFN 集合并集：

```text
M_pfn(t) = page_size × |PFNs(被测进程映射) ∪ PFNs(相关 backing 驻留)|
```

覆盖 QEMU/VMM、backend、controller/auxiliary、来源正文和索引、catalog、保留 RAM/disk 快照、映射之外的文件缓存及打开后已 unlink 的相关对象。同一页只计一次。guest Cached、PSS、设备 memmap 属于解释项，不能再与总量相加。物理 page table 和其他内核内存若不在该并集中，单独报告覆盖缺口，不能把 PFN 并集叫作完整系统内存。

连续部署曲线使用包含全部 worker/daemon 的父 cgroup `memory.current`；峰值使用 `memory.peak`。确认文件页的 first-touch 记账位于这个部署 cgroup 内；共享模板预先在外部 cgroup 加载会造成漏记。使用新隔离环境或经过核验的记账初始化，并以独立 PFN/backing 核对校准。外部服务不能放在测量边界外。

建议 100 ms 采样，pilot 比较 50/100/200 ms 的 CPU 和积分误差。PFN、逐文件驻留等重探针只在独立观察运行和少量里程碑执行；双次采样不稳定或覆盖缺失时标 PARTIAL，不能当原子快照。PFN 不可得的系统可报告 PSS/backing 估计和 cgroup 数据，但不能伪称已经完成唯一物理页验证。

记录空闲宿主/VM 成本，但主表使用完整部署量；扣除 idle 的增量量作为补充。N 不同时，保留父 VM、模板 holder 和所有未释放切点，即使它们不执行 suffix。

### 4.2 内存时间积分和有效吞吐

```text
GiB·s = ∫ M_deploy(t) / 2^30 dt
cost_per_completed_job = GiB·s / 完成且通过预定检查的逻辑任务数
throughput = 完成的逻辑任务数 / 观测墙钟
```

积分使用相同资源范围和采样方法，标明是 cgroup 部署积分还是稀疏 PFN 估计。至少报告两个窗口：业务完成之前，以及所有保留状态释放之前。单独设置保留寿命实验，不能只让一方在任务结束后保留快照。

语义正确性失败不计入有效完成数；预期的探索失败工具仍是轨迹组成部分，不自动等于整个逻辑任务失败。需要分别公布超时、OOM、基础设施错误、回放不一致和应用原判题结果。

在同一 controller 策略下，每个后端完成相同逻辑任务/分支树。跨 TVCache 开关比较时同时给出实际执行工具数与逻辑请求数，防止跳过命中动作导致吞吐分母改变。

### 4.3 基础、历史与私有来源

每个页按当前可见版本归类：

- **base**：可见内容版本来自初始封存来源的页。
- **history**：可见内容版本来自运行中 checkpoint 新封存来源的页。
- **private**：各分支当前可写版本中新修改、尚未封存的文件页。

这是内容来源维度，另有物理实现维度：宿主共享来源页、每 VM 普通文件缓存、快照中保留的副本。**小文件 fallback 中的 base/history 内容仍按原来源归因**，不能全部改记 private。解释器堆、read 缓冲等匿名内存以及元数据单列，不凭内容相似给它们贴文件层标签。

同一运行内的归因坐标为 `(layer identity, source offset, page version)`；同一路径跨代可对应不同来源，同文件内可混合 base/history。跨系统运行用逻辑切点和文件版本建立对应，不直接比较两次运行的 UUID 或 PFN 数值。目录名、安装阶段标签或文件 hash 相同不能代替版本归因。

正文分别给出实际请求、mmap demand fault、安装 PTE 覆盖、读取 I/O 和驻留。fault-around、预读和 2 MiB 来源大页带来的覆盖不都等于有效需求；热 mmap 没有新 fault 也可能继续读取。只观察 fault 的记录应标为 demand 的部分证据，需要已知 probe / 其他访问记录补充，不能自称精确全量读集。

### 4.4 增量共享的直接效应

对于同任务、同样本、同事件：

```text
ΔM_incremental(t) = M_Base-DAX(t) − M_IDAX(t)
ΔA_incremental    = GiB·s_Base-DAX − GiB·s_IDAX
ΔT_incremental    = T_job_Base-DAX − T_job_IDAX
```

先报告绝对 MiB、GiB·s、毫秒，再报告相对值。文件正文减少与 RAM 快照减少可能相互影响，采用互斥 PFN 分区，避免把退出 guest RAM 的同一文件页算两次收益。

按各 VM 逻辑可复用读集计算的 `Σ|R_i| − |∪R_i|` 仅是重复需求上界。baseline 可能已经通过 RAM snapshot CoW 使用相同 PFN，必须观察其实际唯一页数；不能按 `(N−1)×文件大小` 直接计算已节省内存。

对于固定工作负载、假定独立复制且无额外放大的简单模型，可画：

```text
potential_shared_saving ≈ (N − 1) × common_eligible_history_bytes
net_saving = 实测减少的重复页和快照驻留 − 新增正文超取/元数据/控制开销
```

模型只解释条件和 break-even，不代替实测。分支重叠不足、checkpoint 后立即私有覆盖或快照很短命时，净收益可能为负。

### 4.5 额外成本

同时报告 CPU 时间、块设备实际读写字节/请求数、fsync 等待、来源超取、catalog/memmap/EPT 大小、快照逻辑大小与实际分配。存储 reflink 的共享 extent 不能按每文件 `du` 简单相加。

离线准备按重复使用次数 K 展示 `T_prepare/K + T_job`，并给 K=1/10/100 的摊销示例；不把准备无限摊薄。索引、训练和布局变换的 CPU、峰值内存和额外存储单列。只读基础 manifest 生成不等同训练访问未来 suffix。

## 5. 冷热、回收与容量

| 状态 | 创建方式与核验 | 适用结论 |
| --- | --- | --- |
| host 冷、guest 冷 | 独立机制运行定向释放正文并核验；清单/索引状态另记 | 冷存储访问；核验开销不藏进某一方工具时间 |
| host 热、guest 无文件页 | 保留共同正文，创建新 VM / 回收 guest 页 | 多 VM 共享后的首次访问 |
| 正文热、映射冷 | 明确 PTE 和 EPT 哪一层被重建 | 映射准备成本；与完整新 VM restore 分开 |
| 自然热切点 | 前缀后直接 checkpoint，不人为 drop cache | 应用主结果 |
| 自然老化 / 压力 | 固定寿命、相同预算，观察真实 reclaim/refault | 基线既有 CoW 页被回收后，新读取是否仍重复 |

应用主实验不在每次 checkpoint 前全局 `drop_caches`。人工冷热只用于清楚标注的机制图；另报告真实前缀结束后的状态。

压力实验在 pilot 后冻结共同预算，例如相同 O 工作负载无压力峰值的 1.25/1.0/0.8/0.6 倍，O/NB/B/I 使用相同绝对 `memory.high/max`，swap=0。记录 reclaim、refault、PSI、throttling、OOM 和后续重读，而非仅报告“运行成功”。

容量以同一主机和 CPU/I/O 预算递增活动任务数，给出吞吐–延迟–内存曲线。延迟阈值在 pilot 后预先固定，例如某任务无压力参考 p95 的 1.2 倍，并将其转换为共同的绝对秒数；不得为每个系统定义不同 SLO。最大稳定规模需同时满足零语义错误、预设基础设施错误率和延迟阈值。至少跨多个独立批次验证，报告测试过的最大合格 N 及上一个失败点，不把稀疏取点声称为精确极限。

## 6. 统计与样本规则

1. **单位。** 独立重复是从相同初始状态重新执行整个任务/分支树；同一次运行内 318 次工具或多个 child 不是独立重复。
2. **轮换。** O/NB/B/I 在同批以平衡顺序轮换，记录时间、主机状态、随机种子和输入身份；初次 pilot 不并入 final。
3. **样本数。** 普通应用主格至少 5 个独立重复；先 3 轮筛查，然后重新冻结配置。正式预算允许时用 10 轮。长任务同样至少 5 轮，资源不足则降低覆盖规模并说明，不能以工具数代替重复数。
4. **汇总。** 报各系统绝对中位数、逐轮点及配对比值的中位数；95% 配对 bootstrap CI 以整次运行重采样。5 次样本的 CI 很粗，应同时展示全点，不声称高精度。
5. **尾延迟。** 微基准至少 30 个独立批次，并收集足够事件（目标至少 10,000 次）才主要讨论 p99；按批次重采样，保留时序相关性。少数完整作业只报告最大值和分布，不拟造稳定 p99。
6. **多任务。** 每任务先统计，再报告未调优任务等权几何平均 speedup；内存成本同时给出绝对总量及明确权重。没有生产事件权重时不计算“真实 fleet 平均收益”。
7. **失败。** 不因耗时大删样本。环境故障按事先定义规则重跑并保留原记录；系统 timeout/OOM/语义失败是结果，不能用成功样本补齐后隐藏。
8. **停止。** 预先设 5/10/30 批次与预算，不反复加样本直到显著。参数或实现改变后使用新批次。改动无关时不反复重跑整套矩阵。

## 7. 正确性、持久性与资源生命周期

利用[已有测试覆盖](../../incremental-dax/docs/TESTING.md)和[最新优化功能记录](../../incremental-dax/improvement/20261129-checkpoint-latency/STEP.md)，补齐下面的验收表。

| 类别 | 必须观察 |
| --- | --- |
| 文件与映射 | read/pread、部分/整页 pwrite、MAP_SHARED 别名、MAP_PRIVATE、mmap 后首次写、truncate、hole、rename、hardlink、unlink-open、inode 重用 |
| 版本 | 基础和至少两代新来源混合；父/兄弟写隔离；旧切点继续恢复；B 模式拒绝新来源但失效仍正确 |
| 持久化 | fsync/fdatasync/O_DSYNC 与 FLUSH/FUA；已确认切点在独立 reopen 后直接字节正确；故障前后可区分未承诺状态 |
| 完整执行 | 活跃进程计数器、FD offset、cwd/env、mmap 和后台任务；恢复第一条工具真实完成 |
| 并发 / 回收 | 同范围并发首访、安装与写/回收竞争、pin/mlock fallback；退出后描述/FD/worker 清理 |
| 故障 | 数据/索引/配置发布、清单更新、RAM 保存、根盘同步、child 恢复等阶段注入；已确认旧切点保持可恢复 |
| 长期 | 保留策略固定时，活跃 binding 与持久层/FD 分别统计；删除不再可达层后仍能恢复全部保留切点 |

内容验证和额外扫描在计时窗口之外，原轨迹自身的校验命令仍按原样计时。异常注入、KASAN/lockdep 在隔离实验中运行。普通进程 kill / reopen 只能证明相应故障模型；若宣称断电耐久性，需要模拟持久设备故障或相应 crash-consistency 测试，不能用源码有 fsync 代替实证。

当前完整 VM 恢复核对本机来源 device/inode，跨主机重新绑定尚待实现。若论文不承诺跨主机迁移，明确限于单机；如果加入该 claim，再增加复制依赖、身份重建、冷恢复和失败清理实验，不将其默认视为已有能力。[恢复限制](../../incremental-dax/docs/NATIVE-CHECKPOINT.md)

## 8. 每次实验的复现产物

每个 run 保存：源码与二进制身份、未提交补丁快照、输入镜像/布局/训练来源、baseline 语义、实际加载路径、完整参数、host 配置、事件图、逐工具结果、时间锚点、轻量内存曲线、峰值、CPU/I/O、失败与清理、正确性结果。元数据和必要的直接字节核对沿用现有实现；额外校验不进入性能热路径，原工作负载自带的 hash/cmp 操作不删除。

建议新增事件和结果 schema，但本计划不假设已实现 CLI：

```text
experiment_id / config_id / build_id / input_id / repeat_id
task_id / trajectory_id / event_id / checkpoint_id / parent_id
state_contract / cache_state / layer_generation
n_children / n_executing / n_retained / n_total_resident
start_monotonic_ns / end_monotonic_ns / status / expected_status
memory_scope / peak_bytes / integral_gib_s / io_bytes / cpu_ns
validation_scope / validation_result / cleanup_result
```

样本原始值不覆盖；派生 CSV/图和排除清单由分析脚本生成。图注写清 N 是否包括父 VM、是否有保留模板、观察/计时窗口、版本、重复数与 CI 单位。完整数据不具备公开条件时提供最小可复现输入和明确访问方式，不只发布一张 summary 图。
