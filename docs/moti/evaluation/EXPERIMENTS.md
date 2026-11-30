# 实验矩阵、图表与实施顺序

本文件定义待执行实验。O/NB/B/I 的含义见 [baseline 方案](BASELINES.md)。下列新增参数、模式和数据接口是需求，不能理解为当前运行器已全部支持。

## 1. 图表与研究问题

| 实验 | 问题 | 主输出 | 优先级 |
| --- | --- | --- | --- |
| E0 计量与输入准入 | 测量是否可信、状态是否相同？ | 配置/任务表、观察器校准、语义验收 | P0，所有主结果前置 |
| E1 应用整体效率 | 相同任务/事件下，净内存和时间收益多少？ | F1：每任务峰值、GiB·s、完整墙钟；固定预算结果接 F5 | P0 |
| E2 增量共享贡献 | 基础共享之外，历史文件页到底贡献多少？ | F2：base/history/private 分解；F3：共读和 break-even 曲线 | P0，论文最关键 |
| E3 生命周期 | 普通 checkpoint、分支准备、首工具是否拖慢任务？ | F4：逐阶段时间和恢复首访；外部系统比较表 | P0 |
| E4 文件路径 | 读、首次 COW、稳定写、同步、元数据开销是什么？ | F6：延迟/吞吐、放大与写比例 | P0 |
| E5 规模与压力 | 节省能否转化为容量，是否干扰其他任务？ | F5：吞吐–延迟–预算；F7：压力/干扰 | P0/P1 |
| E6 长历史 | 映射稳定是否也意味着层/FD/快照稳定？ | F8：代数、活跃数据和资源曲线 | P1，长期 claim 前置 |
| E7 消融与泛化 | 哪项优化有贡献、对未知 suffix 是否有效？ | F9：消融和未训练任务的内存–时延散点 | P1 |
| E8 controller / RL | 存储收益是否进入实际 rollout 关键路径？ | 事件时间线、在线吞吐、训练 step/奖励；可与 F5 组合 | controller P1；训练 claim 前置 |
| E9 正确性与失败恢复 | 性能是否建立在正确状态与完成语义上？ | 覆盖矩阵、失败清理和保留切点验证 | P0 持续执行 |

图数可随稿件合并，实验不因删图而省去。当前证据与缺口见 [总览](README.md)。

## 2. E0：冻结、校准和负载准入

### 版本冻结

先完成 checkpoint P5 的当前候选验收，再选 I 的论文版本。保留 C0/S1 作开发历史，不与新版本混算。当前候选采用 `fanout-pipeline=auto`、`ram-writeback=on`、`catalog-retirement=auto`、`prepare-mode=off`；实际加载文件必须随 run 记录。[阶段记录](../../incremental-dax/improvement/20261129-checkpoint-latency/STEP.md)

补 NB 和 B 模式的生命周期、数据一致性与来源 PFN 验证。把可共同使用的 RAM 传输/页报告等优化给到各方，后端特定改动在 NB/B/I 内对齐。[baseline 实现条件](BASELINES.md)

### 观察器校准

用 Matplotlib、Django，加一个有后台构建的 CompCert 子段，比较三种采集：轻量时间/cgroup；同等持续时间的等待；旧全树冻结扫描。每组 5 次，保持同一输入与固定动作，报告完整墙钟、Slab/Buffers、峰值、后续工具时延和后台任务推进。

校准不是把一个固定内存差从旧结果减掉。根据扰动选择主采样频率；归因/PFN/FIEMAP 独立运行。为每条任务记录预期退出序列、实际验证范围、payload/mirror 完整性、挂载与后台依赖。[工作负载准入](WORKLOADS.md)

**产物：** 版本 manifest、四方 smoke、观察器报告、8 个输入 manifest、可执行事件图、失败/排除清单。E0 未通过的任务不进入性能主表，但仍保留准入失败记录。

## 3. E1：应用主结果

8 个种子任务分别运行两个场景，默认每格 5 次独立重复：

| 场景 | 固定内容 | 目的 |
| --- | --- | --- |
| 单实例完整轨迹 | N=1，无额外中途 fork；仅执行该场景实际要求的保存/清理 | 测没有多 VM 共享时的开销与完整工具兼容性 |
| N=4 的预定义分支事件 | 相同前缀、切点、suffix、持久边界和保留策略 | 测常见小 fanout 的净收益；N 包括执行后缀的父实例时必须明示 |

第一批规模是 **8 任务 × 4 配置 × 2 场景 × 5 重复 = 320 个完整运行**，不含 pilot、外部系统和诊断。长 CompCert 的原等待保留，调度需预留相应时间；不把 318 个工具当作免费重复。

三条本地 Exp3 可使用已有不同 suffix；外部线性任务第一批分支属于 controlled fanout。F1 用不同标记注明来源，不能统一称作真实 RL 分支。取得新不同延续/实际 controller 事件后，再补主图中相应“真实分支”行，并单独保留旧机制运行。

F1 每任务至少呈现：部署峰值、GiB·s、完整 `T_job`、成功/失败；正文给绝对量与配对比。附录补启动、首工具、guest 工具累计、等待、保存、恢复、清理、CPU/I/O。Xarray 单列调优组，其余任务显示未调优结果。应用总时间中 checkpoint 比重很低时，按实测报告，不能只截取最有利的后缀。

外部系统第一批选择：Xarray、PDF.js、CompCert 的可比较子集，以及一个小工作集。优先 DeltaBox；AgentENV 和原始 TrEnv-X 重用已经部署的三任务输入。外部数据另表，不与同栈四方混成一个“只差 FS”的因果比较。

## 4. E2：证明增量部分的贡献

### 真实前缀后的历史页

优先 PDF.js 步骤 1、C4 步骤 25、CompCert 步骤 257、Cython 步骤 81 后的切点；同时保留 Xarray 的较小增量作为对照。[切点与来源](WORKLOADS.md#3-推荐的具体切点)

每个切点记录：

1. 前缀新写入、最终封存、仍可见的字节和文件数；稀疏洞/尾页/小文件 eligibility 单列。
2. 后缀实际读取的 base/history/private 范围；各分支交集、并集及访问时序。
3. O/NB/B/I 的实际宿主 PFN 重复与共享、来源驻留、普通缓存、快照、元数据。
4. B→I 的净 MiB / GiB·s 差、保存/ready 的额外时延及 `T_job` 差。

F2 以来源类型和互斥物理分区堆叠。预期不是所有任务都正收益：若 PDF.js 的读取主要是未训练小文件，或 C4 解压很快私有化/删除输入，就报告这种边界。至少两个家族出现可验证的新封存页共读，才足以支撑广义的增量应用价值；其余结果不删除。

### 受控 break-even

采用真实来源与相同持久语义，单独构造可精确计量的合成页集。基准锚点：总执行 VM 数 N=4，每 VM 读取 256 MiB 历史页，100% 共同读集，1% 私有覆盖；N=1 时无额外 child。

| 变量 | 建议取值 | 固定 / 解释 |
| --- | --- | --- |
| N | 1/2/4/8/16 | N 为执行者总数；额外 retained holder 单独记录 |
| 历史共同集 | 0/32/256/1024 MiB | 0 是只有基础共享的负对照；需满足实际 RAM 预算 |
| 共同读集比例 ρ | 0/0.25/0.5/1 | 每 VM 的固定总读集由共同区域与互不相交私有区域组成；不是模糊的 pairwise Jaccard |
| 写入比例 | 0/1/10/100% | 同时区分首次 COW 与后续私有写 |
| 切点状态 | 自然热、老化、压力回收 | 人工冷只放机制组 |
| 来源重用次数 | 1/2/4/8 | 同样后缀重复与不同后缀分别标记 |
| 快照保留 | 0/1/10/60 s 的后缀完成后保留时间 | 运行期间的必要存活始终计入；“0”不是零生命周期 |

不跑完整笛卡尔积。先单变量扫描，再做 N×ρ 和写比例×历史集两个交互子矩阵；每格 5 次。F3 画净内存/积分差和额外 ready 时间，标明转正边界。实际 baseline 现有 RAM CoW 从 PFN 数据扣除，不用理论重复页总和当实测收益。[内存公式](METHODOLOGY.md#4-内存与成本)

## 5. E3：checkpoint、fanout、恢复与首工具

首先复用当前 `trajectory-a / trajectory-b / trajectory-large`，它们分别提供应用读序列、八轮混合写与 256 MiB 写集。现有 A 只含固定 Xarray 工具，不代表完整 agent；新增真实完整轨迹的连续保存记录。

| 子实验 | 负载与控制变量 | 输出 |
| --- | --- | --- |
| 普通 checkpoint | 零变化、168 个小文件、共享大文件；变化 inode 0/10/100/1000/10000，先固定总写字节 | request-return、freeze、writeback、seal/sync、布局、发布、thaw/退休；下一工具 |
| 增量性 | 总文件数 1k/10k/100k，固定变化数；随后固定总量增加变化数 | 时间是否主要随变化量增长；小文件资格过滤的 FIEMAP/RPC 数 |
| fanout | N=2/4/8/16，先固定切点；同时/250 ms 错峰启动 | 保存、交接、页报告、RAM/rootfs 持久化、逐 child restore、全体 ready |
| 恢复首访 | 热共享页、父 VM 未访问页、已私有页；恢复第一条真实工具 | ready 是否把初始化转移到首工具；首次与重复访问分别报告 |
| 历史切点 | 热保留、释放 VM 后从耐久快照、本地正文冷恢复 | 热路径/慢路径及保留成本 |
| 推理窗口 | 0/0.5/1/2/5 s 固定 delay，再实际推理 | 真实阻塞、后台 CPU/I/O、工具和模型吞吐干扰 |

F4 给出各阶段墙钟与重叠关系；不要把不同中位数相加。展示所有 child 的 ready 分布与最慢者，不只报告最快恢复。外部 DeltaBox 使用相同完成边界，热模板和冷恢复都包括，详见 [比较方案](BASELINES.md#3-deltabox-的具体落地方式)。

当普通 FS checkpoint 仅持久化文件时，不声称它已经保存了任意进程/RAM。计算 clone-from-existing 时，也不能把 IDAX 的完整保存成本加进来而让 baseline 使用现成模板，或反过来。

## 6. E4：文件系统性能和放大

采用已有小程序和写回测试，必要时补固定版本 fio / 自定义 POSIX probe。工具名本身不能定义语义：写入是否包含 fsync、read 是否含 open、mmap 是逐页读一字节还是全正文读取，都必须写明。

| 路径 | 参数 | 关注指标 |
| --- | --- | --- |
| 顺序 read / mmap | 32/256/1024 MiB；4 KiB/64 KiB/1 MiB 请求；冷/热/映射重建 | 含 open 延迟、CPU、有效/实际 I/O、request 数 |
| 稀疏 read / mmap | 256 MiB 文件内 1024 个 4 KiB 页；随机种子固定，另变密度 | 来源驻留放大、磁盘放大、PTE/EPT 和描述开销 |
| 首次 COW | 普通页、共享无 mmap、共享已有 mmap；整页/部分页；1%/100% 覆盖 | 首次转换与别名维护；私有重写作对照 |
| 同步写 | 周期 fsync、最终 fsync、fdatasync、O_DSYNC，1/4 个 writer | 写、同步、journal/backend 屏障分布、吞吐与 p99 |
| 元数据 | 固定小文件树 create/stat/open/rename/unlink/hardlink，1/4/16 线程 | shared 路径之外是否回归，checkpoint 变化跟踪开销 |
| 混合/负例 | CPU 主导局部测试、低共读、100% 写、未训练小文件 | 方法适用边界、固定成本 |

先复核已知问题：稀疏有效读取 4 MiB 曾产生 272 MiB 来源驻留；大共享 mmap 全覆盖写曾慢于 block；恢复首次共享扫描也曾较慢。这些都是**历史版本定位线索**，需要在冻结 I/O 上重测。[已有结果](../../incremental-dax/performance/RESULTS.md)

尾延迟采用至少 30 批次及足够事件，完整应用仅有 5 次时不报告稳定 p99。文件 THP、hint、fault-around 与 guest RAM THP 分开控制，不将其全部叫作“大页开关”。

## 7. E5：容量、压力和性能干扰

### 固定预算的部署收益

在直接宿主或明确记录的隔离平台上，增加同一任务的执行 VM 数，再运行多个 task group 的混合队列。默认 N=1/2/4/8/16，32/64 只有资源与运行器支持后才加入。混合任务使用预先固定等权或明确配比，不冒充线上任务分布。

分别测：同一祖先的大 fanout、不同任务/不同祖先的小 fanout 混合。后者可检验只有共同来源身份才能共享的限制，不假设不同镜像中的相同内容自动去重。

固定 CPU/I/O/内存预算，给出 throughput、p50/p95 请求延迟、最慢后缀、OOM/失败、PSI、GiB·s，以及满足共同 SLO 的最大已验证规模。固定 closed-loop 并发用于容量，再用相同 open-loop 到达 trace 检查排队；不给某系统额外降低到达率。

**内存减少 31.3% 不能直接换算成可多承载 45.6% 的任务。** CPU、存储、controller 和 tail latency 也可能先饱和，容量必须实测。

### 回收与隔离

压力档按共同 baseline pilot 峰值的 1.25/1.0/0.8/0.6 倍冻结；记录回收后 history 的重新读取和来源映射重建。另设一个固定 victim 工具工作负载，在旁边启动 0/1/4/8 个有分支的 task group，观察 victim p95、吞吐与 CPU/I/O/内存压力。

共享正文不自动保证性能隔离。将 CPU 争用、来源 I/O 争用和回收争用分开施加；各方相同放置。此项借鉴 AgileLog 对父任务受 fork 干扰的检验，而不声称 IDAX 已实现其 broker 级隔离。[参考说明](REFERENCES.md)

## 8. E6：层数、保留历史与长期资源

| 场景 | 设置 | 判断标准 |
| --- | --- | --- |
| 固定活跃集反复覆盖 | 1/8/32/64/128/256 代，条件允许扩至 1024；每代 4 MiB 覆盖 | 固定活跃数据与保留点时，映射、FD、索引、持久层是否收敛 |
| 持续追加 | 同样代数，每代新增不同范围 | 区分必需活跃数据增长与管理泄漏；按活跃字节归一化 |
| 分支树与淘汰 | 每若干代产生 N=4；保留最近 2 个或 8/32 个切点；加入长期旧根 | 删除不再可达快照后资源是否下降，全部保留切点仍可恢复 |
| 老层访问 | 读取最旧仍可见数据、最新数据和多来源同文件 | 查询/恢复成本随深度变化；合并后成本和暂停 |

逐代保存持久层数、live/零引用 binding、QEMU/backend FD、catalog/索引、设备描述、aperture、快照分配与驻留、checkpoint/restore/首工具。资源趋势至少做 3 次独立生命周期运行；不是拿 256 个相关代次当 256 个重复。

最新记录已显示映射 binding 可以保持少量，但持久层/后端 FD 仍增长；层依赖裁剪和合并尚未完全解决。[生命周期现状](../../incremental-dax/docs/NATIVE-CHECKPOINT.md) 若 GC/compaction 尚未实现，照实测增长并限制长期 claim，不画不存在的“有 GC”配置。

## 9. E7：消融与未训练访问

消融优先选择 Xarray、PDF.js、CompCert、一个小工作集和受控稀疏 probe；主参数先冻结。每次只改变一项，确认来源范围/持久语义仍相同，报告内存、完整时间和 CPU/I/O，不能只挑单指标收益。

| 设计 | 对照 | 需要解释 |
| --- | --- | --- |
| 增量来源共享 | B vs I | 核心贡献，所有主任务必测 |
| 直接映射 | NB vs I | 相同 native 后端下的正文共享与转换成本 |
| 清单准备/发布 | 运行时发现 vs prepared；JSON vs 二进制，保留等价覆盖 | 在线节省、离线成本、每 VM 对象和 RPC |
| 描述登记 | 全量 / 实际访问 / 训练预登记 | memmap 固定开销与新范围首访 |
| 来源布局 | 原布局 / 独立训练聚集；同栈各方同布局 | 共享机制与布局贡献分离；跨任务泛化 |
| hint / 来源 THP | 4/64/256 KiB 提示及自适应策略；THP 条件独立注明 | 时延与超取的 Pareto 曲线 |
| 小文件策略 | 0/64/512 KiB 门槛 | npm/Coq 等小文件的共享资格与元数据成本 |
| 交接时机 | 普通 checkpoint 交接 / 仅 fanout 交接 | 单条 rollout 的热缓存与最终准备成本 |
| 回收 | 无主动回收 / 工具间 / 运行期 | 节省是否被下一工具 refault 和扫描 CPU 抵消 |
| checkpoint 优化 | 单次冻结、RAM FD 传输、页报告、异步写回、退休判断逐项 | 通用优化与 DAX 特有优化分别归因 |
| 运行期准备 | off / idle / runtime；独立重复验证 | 当前默认 off；不能因为曾实现就默认有益 |

主结论依赖的消融至少 5 轮，只有 1–3 轮的开发筛选放附录并标样本数。组合收益用实际完整运行，不能把各项节省简单相加。原始旧版本 N0→I 的整体提升不等于某一机制的单独贡献。

泛化给出两条轴：同镜像未知模块/测试后缀；完全新任务/应用家族。主结果不使用未来 suffix 训练。对新文件或未训练文件导致的 fallback，记录比例并展示实际收益下降。

## 10. E8：controller 与真正的 RL 结果

第一层是**固定事件 replay**：输入包含完整分支/保存/恢复/释放图；所有系统处理相同事件和工具。获得环境资源的条件收益，不调用模型重新规划。

第二层是**在线 controller**：至少接一个实际 TVCache 或 tree-search 控制器，使用固定模型输出序列或实际模型，记录两者区别。在线缓存命中、排队、eviction 和 snapshot readiness 可以受时延影响，不能强行将它与固定 replay 合并。TVCache 四个接口在当前开源客户端可借鉴，但 Terminal-Bench adapter 需要实现/核实。[公开代码](https://github.com/TVCache/TVCache)

第三层仅在声称 RL training speedup 时必须完成：一个固定模型、固定 task pool、rollouts=4/8/16，O 或 NB 与 I 为最小对照，B 用于增量归因；固定 token/sample budget、训练算法、模型精度、GPU 和调度。至少 3 个独立 seed，报告 training-step 墙钟、环境排队、GPU 等待/利用率、有效样本/小时、奖励/成功率和资源账单。少量 seed 只能提供有限质量证据，不宣称已经证明所有学习曲线等价。

CPU sandbox 节省不等于总训练节省；模型推理/优化步骤可能占主导。若只有固定 delay 注入，论文写“在给定推理窗口下的 rollout 场景”，不写实测训练加速。GPU 与推理服务目前不是本计划已验证可用的环境。

## 11. 现有代码复用与新增工作

| 现有入口 | 可以复用 | 必须补的能力 |
| --- | --- | --- |
| [checkpoint_final_lab.py](../../incremental-dax/performance/scripts/checkpoint_final_lab.py) | 每样本新 L1、轮换 C0/C1/O、配置和清理记录 | NB/B 版本打包、通用任务 manifest、正式版本冻结 |
| [checkpoint_trajectory.py](../../incremental-dax/performance/scripts/checkpoint_trajectory.py) | 连续工具/checkpoint、时间锚点、控制分解 | 持续 shell/async adapter、外部任务、独立工具/事件图 |
| [demand_branch.py](../../incremental-dax/performance/scripts/demand_branch.py) | 保存、三个 child 完整恢复、后缀和失败清理 | 可变 fanout、CPU/NUMA 分配、异构 suffix、每 child 生命周期与保留策略 |
| [sparse_agent.py](../../incremental-dax/performance/scripts/sparse_agent.py) 与[相关脚本索引](../../incremental-dax/performance/scripts/README.md) | 原三任务的输入与应用回放基础 | 冻结当前实现下完整三任务对照；与新事件 schema 统一 |
| [memory_footprint.py](../../incremental-dax/performance/scripts/memory_footprint.py)、[memory_results.py](../../incremental-dax/performance/scripts/memory_results.py) | PFN 并集、分区闭合和旧矩阵解析 | base/history 归因、cgroup 连续积分、遗漏/不稳定覆盖标志；不只匹配旧 variant 名 |
| [host_pressure.py](../../incremental-dax/performance/scripts/host_pressure.py) | PSI/调度/I/O 诊断 | 正式 capacity runner、共同预算/SLO、排队和失败统计；此脚本本身不是压力产生器 |
| [memory_rollout.py](../../incremental-dax/performance/scripts/memory_rollout.py) | 多代覆盖、旧切点及清理检查 | 256+ 代、分支保留/淘汰、真实 GC 与层依赖统计 |
| [checkpoint_results.py](../../incremental-dax/performance/scripts/checkpoint_results.py) | 当前阶段分解与配对结果 | 多任务整次运行 bootstrap、artifact CSV、全量失败保留 |

目前代码仍固定 Xarray fixture、三个 child 和若干 CPU 编号；O/NB/B/I 的新矩阵不能通过简单改 `--systems` 字符串完成。实现 adapter、eligibility 和计量后才生成正式可执行命令，避免在计划里提供实际不存在的 `--base-only` 或 `--fanout 16`。

## 12. 分阶段交付

| 阶段 | 交付 | 完成条件 |
| --- | --- | --- |
| P0a 冻结/计量 | E0、NB/B、输入包清单、低扰动计量 | 四方正确、时间与内存范围闭合；新任务不缺执行 payload |
| P0b 最小贡献闭环 | PDF.js/C4/CompCert + Xarray，N=1/4；每格 5 次 | 明确 history 复用、B→I 净效应和额外准备；正负结果齐全 |
| P0c 完整种子套件 | E1、E3、E4；8 任务 320 次主体运行 | 所有业务输出/原退出范围可审计；各版本同批可比 |
| P1a 外部与资源 | DeltaBox / TrEnv-X / virtiofs 审计，E5 | 外部完成边界明确；容量和压力有实际曲线 |
| P1b 设计解释 | E6/E7、至少一个在线 controller | 长期增长如实呈现；未知 suffix 不泄漏训练信息 |
| P2 投稿扩展 | 20+ 独立轨迹；必要的 RL 训练、跨机或更多外部系统 | 仅为保留的论文 claim 补证据，不无目的扩大所有组合 |

各阶段按输入可用性与实现完成度推进，不能承诺尚未验证的资源上一定达到 N=64 或跨主机恢复。若 P0b 发现后续封存页很少共读，应优先调整论文适用条件和场景证据，而非继续扩大一个只证明基础共享的矩阵。
