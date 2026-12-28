# IDAX 优化生效清单

2026-12-28 · [阶段索引](README.md) · [小图对照与复算](standard-kvm/results/CURRENT.md) · [真实任务验收](agent-rollout/results/ACCEPTANCE.md) · [原计划](agent-rollout/PLAN.md) · [论文评测口径](../docs/evaluation/README.md)

## 当前选择

[GPT 两系统复测](gpt/results/ACCEPTANCE.md)沿用 stream 和下述 S/I 配置。两轮 48 对的峰值几何平均下降 14.66%，仍有工具长尾。见[逐图汇总](gpt/results/summary.csv)。GPT 在线采样显式添加 `--model gpt-6.1-sol`，禁止回退。图清单、查看和矩阵执行用 `--branch-gpt` 选择该批。原 `branch-*` 采样默认使用 Flash，旧图、内核、VMM 与系统开关均保持不变。

[Flash 多分支实验](branching/results/ACCEPTANCE.md)单独使用 `branch-bpo`、`branch-tvcache` 和 `branch-patr`。沿用下述 stream 构建与开关，对比同栈 S 和 I。三种采样与回放策略改变应用层执行图，内核、VMM 和常规默认保持原样。图与结果独立于早期 `agent-*` 实验，见[复现指引](../evaluation/docs/branching.md)。

[主实验](../evaluation/docs/README.md)固定 stream，显式使用 `--guest 1x4096 --standard-stream buffered --guest-expedited`。I 为 C 加 `--handoff indexed`，TrEnv-X 为同栈 S 代理。两者逐组独立准备运行环境，共用封存后备。A 使用上游安装。原生 Firecracker + XFS reflink 和 E2B 待接入。历史构建与关闭组件的对照只供复算和诊断。

**常规集成默认 C 未改变。** 旧层按需 DAX 只读共享，新写走私有 ext4 缓存和块写层。保存时冻结、写回、封层，确认根后主动交接，后继按代次重绑。标准 KVM 的新组合需要显式选择，完整功能对应臂 C。

| 场景 | 批次选择和安装 | 结论 |
| --- | --- | --- |
| 上游对照 A | 普通 `init`，`replay … A`，`build/fair/upstream` | AgentENV 原安装，Unsafe，持久刷盘保证未知 |
| [EPCC 八任务](llm/results/ACCEPTANCE.md)，显式实验 | A 上 `sample` 选择 `agent-bpo`、`agent-tvcache` 或 `agent-patr`，原两轮性能对照采用下行 readahead 安装与开关 | [采样与配对回放](../evaluation/docs/agent.md)。默认不联网，重放使用冻结参数与零模型等待。两轮保持图的位置，交换两臂先后 |
| [受控端到端复测](readiness/results/ACCEPTANCE.md)，显式实验 | `init BATCH --guest 1x4096 --standard-readahead buffered --guest-expedited`，S 对 C 加 `--handoff indexed` | [两轮配对](../evaluation/docs/replay.md)统一开启基底按需预读，复用制备镜像。标准宿主，12 GiB，等待归零。普通 init 不变 |
| [交接页重读](stream/results/ACCEPTANCE.md)，显式实验 | 在上述配置将 `--standard-readahead` 换为 [`--standard-stream`](../evaluation/setup/README.md#交接页重读与大读预填)，S 和 C 同构建 | SQLite PATR 的重复提示减少，DistilBERT 仍有冷读长尾。首次验证四图，另有下行三图复核。衍生的 `--standard-demand` 增加两臂绝对耗时，仅留作负面对照 |
| [逐组复核](latency/results/ACCEPTANCE.md)，保留 stream | `--standard-readaround buffered --guest-expedited` 在 stream 上仅替换 VMM，基础镜像使用 `MADV_SEQUENTIAL` | C4 绝对耗时增加，放弃顺序策略。仅供复现实验，不进入主表。主表两臂保留 `MADV_NORMAL` |
| 五图初测 IDAX | `init BATCH --standard-wake buffered --guest-expedited`，`build/standard-kvm-wake/integrated` | [五图初测](agent-rollout/results/ACCEPTANCE.md)合计用时少 17.03%，内存积分低 50.49%。制备成本较高，17/72 次恢复较慢。保留显式选择 |
| 同构建消融 S / M | 在上述完整 wake 配置下，S 关闭增量 DAX 与交接，M 只关闭交接，均保留增量封层和父 RAM 写时复制 | [六任务选型](workload-matrix/results/ACCEPTANCE.md)列出验证范围。[跨代共享](../evaluation/docs/cache-reuse.md)的逐页物理归因待验证 |
| 回放规格与定向归还，显式实验 | `init` 可在构建参数前加 `--guest 1x4096` 或边界规格 `2x768`。完整 wake 上的 C 可选 `--handoff journal` 或 `--handoff discard`，登记写入，后者再定向归还。常规 C 保持 mode 0、归还关闭 | [四次发布](cache-reuse/results/ACCEPTANCE.md)两轮峰值与积分下降，后继更慢。全库重读时整图变慢。保留实验入口，未修改默认值 |
| [写入索引与独立归还](indexed-handoff/results/ACCEPTANCE.md)，显式实验 | `init BATCH --standard-indexed buffered --guest-expedited`，同一构建的 C 加 `--handoff indexed`。S 继续共享基底，M 只增加按需共享 | [开关对照](../evaluation/workloads/README.md#按写入索引交接)保留常规 C、独立归还、只登记位图和旧 W/T。C4 四次发布中四轮峰值均降低，交付工具均变慢。Ruff 长图单对积分低 13.8%。回退用新批次并省略 `--handoff` |
| [DAX 首读与多分支探索](firstread/results/ACCEPTANCE.md)，显式实验 | `init BATCH --guest 1x4096 --standard-firstread buffered --guest-expedited`，同一内核比较 S 和 C 加 `--handoff indexed` | [早期首读构建](../evaluation/setup/README.md#首读批量准备-guest)用于复现十八图。大块读的后继工具耗时下降，扩大连续映射窗口两次变慢，保留为实验对照 |
| [仅保留批读优化](firstread/results/ACCEPTANCE.md#首读对照与取舍)，显式实验 | 同上，将初始化选项换为 `--standard-bulk` | [bulk 构建](../evaluation/setup/README.md#仅保留批读优化的-guest)恢复原映射窗口。仅在两张 C4 图试跑，完整矩阵待验证。常规集成和 indexed 均未变更 |
| [冷启动与工具长尾](tail/results/ACCEPTANCE.md) | 显式 `--standard-readahead buffered --guest-expedited` 仅改 firstread 的 VMM。通用回放可用 `repeat` 复用封存镜像 | [按需预读](../evaluation/setup/README.md#基础镜像按需预读)同时用于 S 和 C。无 DNS 监听与本 cgroup 压力计数进入通用执行器 |
| 标准宿主回退 B | 新批次 `init BATCH --host-source off`，`build/unpatched-host/integrated` | 强制关闭私有调用，保留标准预填、共享和版本重绑 |
| 定制宿主 K | 同一独立安装，显式 `--host-source on` | 历史[裸机基线](standard-kvm/results/BASELINE.md)与[三轮验收](standard-kvm/results/ACCEPTANCE.md#第三步验收)，不与上游 A 混算 |
| 常规集成 C | [常规配置](../IDAX_sandbox/docs/runbook.md)，评测普通 `init` 选 `opt19-next/integrated` 的 C | 仍要求宿主扩展。标准宿主不能直接套用该配置 |

### 标准 KVM 上的有效组合

核对 [构建清单与目标](../evaluation/workloads/runner/vm/target.py)、[运行策略](../evaluation/workloads/runner/vm/host_source.py)和 [guest 读回](../evaluation/workloads/runner/vm/damon.py)。安装目录均位于 `IDAX_sandbox/build/`。`wake` 是构建简称，历史文件图称为 W。后面的写回片段也有一组名为 W，两者参数不同。

- **读与恢复**　`host_source=off`、`standard_prefault=ahead`、`restore_order=longest`。顺序窗口内合并单页解析，通过验证的连续段给出读取建议。每 VM 最多预填 128 KiB，RAM 快照下层 buffered，根盘继续 Direct I/O。详见[构建链](../evaluation/setup/README.md#同机读写与保存恢复)。
- **保存**　按候选稀疏读取页表、按字扫描，跳过已全部报告的空闲页链表。独占 RAM 临时文件可并行回读，失败走完整重算。启用 `IDAX_RAM_STREAM_HASH=on`，保留发布、同步及父退出核验。
- **交接与控制**　[冷父首次交接](standard-kvm/results/PARENT.md)对确认的基底最多提示 64 段、4 MiB。保留本地 HTTP、envd 和 guest 引导优化。服务端缓冲元数据读写，原生基底未命中时提交不可变层写回。guest 启动读回 `rcupdate.rcu_expedited=1` 和两个 normal 选项为零。见[恢复和冻结证据](standard-kvm/results/LIFECYCLE.md)。
- **历史层管理**　[五图回执复核](hpdc27/results/ACCEPTANCE.md#五图机制复核)确认 `IDAX_COMPACT_MODE=auto` 和 `IDAX_COMPACT_SELECTIVE=on`，23 次保存均未触发压实。Native GC、旧绑定退役和冻结态清退沿用开启的默认值，未量出 Native GC 净释放量。独立的 `--versions` 实验不在这一组合内。
- **不在当前组合**　`cold`、`window`、`base`、`holes`、`placement` 和 `handoff-placement` 只留历史实现及回归，需要复查时另行构建。按需 guest 文件后备与原位提交已撤回。旧 `base` 安装与现用的 `readahead` 安装分开。后者在 firstread 上复用基底预读补丁。当前[长尾复测](readiness/results/ACCEPTANCE.md)保留全部慢样本。

### 其他独立实验

| 入口 | 适用范围与边界 |
| --- | --- |
| [版本回收](standard-kvm/results/EVIDENCE.md#版本回收) | `version-reclamation/integrated` 的 `--versions off/discard/defer/reuse` 分别对照关释放、逐根释放、推迟和本批范围复用。Ruff 两轮少读约 46%，尚无稳定内存收益证明 |
| [文件生命周期](standard-kvm/results/EVIDENCE.md#文件生命周期) | `lifecycle`、`--trace-sources` 和 `--trace-layout` 只做诊断。标准路径保留 Native GC 与选择性压实 |
| [写回前检索与分叉后共享](standard-kvm/results/EVIDENCE.md#分叉与历史检索) | `--trace-content`、`--trace-writers`、`--trace-branches` 分批使用，不能把匹配量视为实际节省。`--late-binding` 为独立原型，未完成机制验收 |
| [历史文件与 pmem 对照](standard-kvm/results/EVIDENCE.md#文件与-pmem-对照) | 保留普通文件、pmem 与 OverlayFS 的机制核验记录。Shale 属于同期工作，不纳入本次论文对照 |

## 评测工具

[HPDC ’27 评测指导](../evaluation/docs/README.md)中的多图并发调度和 Native GC 开关对照仍待接入。`--versions off` 仍启用 Native GC。

[宿主运行时](../evaluation/AgentSandboxBench/README.md)保留 `light` 和 `off`，已移除暂停式校准、旧缓存补丁和独立的 Shale 原型。普通文件和 pmem 诊断改由 [checkpoint/files](../evaluation/checkpoint/files/README.md) 维护。新增的[六个复算命令](../evaluation/checkpoint/README.md#离线复算)只处理回执，沿用原来的构建和测量边界。见[整理验收](repository-cleanup/results/ACCEPTANCE.md)。

## 历史写回与交接配置

以下组名只用于 [opt19-next 诊断和片段](standard-kvm/results/EVIDENCE.md#保存与交接)。标准 KVM 当前组合请用上方表格。

| 组 | 生效范围 | 目的与结论 |
| --- | --- | --- |
| A | 上游 AgentENV + OverlayBD 对照，在线采样固定使用 A | 6.18 内核、Unsafe。与集成组只比较同机可恢复成本，断电语义未知 |
| S | 手选，仅基底 DAX，保持增量封层与父 RAM CoW | 隔离增量读映射的效果 |
| M | 手选，允许合格增量按需 DAX，关主动交接 | 大图 Ruff 在等额录制等待下相对 S 宿主读量减少 52.50%。作为评估主动交接是否值得的基线 |
| C | 常规集成默认，在 M 上加全量主动交接 | 同一 Ruff 大图比 M 多花 31.87% 创建时间。评估开销时保留 C 对照 |
| R / W | 仅实验构建。`handoff_mode` 默认 0，1 首次修改登记，2 再复用有效写回提示。定版 W 还启用紧凑传输 | [受控图](standard-kvm/results/evidence/opt_controls.csv)四次创建 W 比 C 快 18.60%，仍比 M 慢 13.98%。正式真实片段的提示复用次数很少 |
| T | 在 W 上显式设置 `discard_handoff=Y`，默认关闭 | DAX 安装成功后暂持旧页，同步通知 VMM，暂停后重验。Django 单项检查的 1,315 页重复正文由 5.14 MiB 降至 0。Ruff 组合版正式交接中的定向等待为 1.08 s |
| B | 在 W 上显式设置 guest `vm.dirty_background_bytes=100663296`，取代默认 10% 后台水位 | Ruff 单项诊断中冻结内少写 791.93 MiB，前后合计多写 44.07 MiB。适用于重写入候选，保留独立开关 |
| TB | 实验套件定版组，组合 T 和 B | 相对 W，Django / Ruff 两次完整创建合计下降 20.44% / 17.80%，整图墙钟下降 1.96% / 1.48%。Django 的 RAM 新增反升 0.74%，Ruff 的内存积分上升 5.64% |
| D | [历史计划](standard-kvm/OWNERSHIP.md)，无可用开关 | [普通写回路径](standard-kvm/results/EXT4.md)未找到可独占撤写的窗口。现行 T 需要成功写回和 DAX 安装 |

每个正式组仅一份有效记录。上述大图、受控图、诊断和真实片段分开解释。TB 采用了不同的写回时机与安装页集合，整体差值不能按单项拆分。详见[逐切点结果](standard-kvm/results/evidence/handoff_cuts.csv)与[未覆盖项](standard-kvm/results/EVIDENCE.md#保存与交接)。

### 如何确认历史片段的配置

1. [构建选择](../evaluation/workloads/runner/vm/target.py)区分常规安装和实验安装。历史片段目标设置 `fair=true`、`branching_zero=true`、`optimization_build="opt19-next"`。A 用 `build/fair/upstream`，其余组用同一实验集成构建。`opt19-next` 的 VMM 含额外 MMIO 和位图，关 T 后仍有这部分代码。
2. [后端](../evaluation/workloads/runner/backends.py)决定 S / M / C，实验中 W / T / B / TB 均由 C 加[显式选项](../evaluation/checkpoint/run.py)构成。统一入口 `suite` 的第五组是 TB。全图 `replay` 只接受 A、S、M、C。早期 A-drop、P、Z、Q 和只换内核的后端已退出注册表。
3. 核对 [receipts](standard-kvm/results/evidence/handoff_receipts.csv) 的构建摘要、镜像、反馈、compact 和 dirty 参数，再看 [guest](standard-kvm/results/evidence/handoff_guest.csv) 的开关及链末计数。`reuse` 表示实际复用，`missed` 表示未登记尝试次数。能力可用或设置开关均不能直接当作命中。
4. [实测取舍](standard-kvm/results/EVIDENCE.md#历史选型)中仍属可选的策略包括空闲回收、脏区间细分、紧凑传输、交接时间预算、流式 RAM 摘要、额外零值打包与预同步。空闲回收在早期 Ruff 降低平均内存 11.98%，首工具 P95 增加 1.59 s。整页覆盖保留原默认，受控试验少复制 83.34 MiB，含同步的总时间未见改善。试过的尾页过滤、变更 inode 提示和连续区间门槛缺少稳定整体收益，已移除对应试验脚本。

## 常规读写、存储与恢复

下表按源码默认和回退路径整理。独立 QEMU 路径与实验安装的差异在各行注明。

| 机制 | 默认状态及触发条件 | 如何核实或回退 |
| --- | --- | --- |
| [ext4 与 radix 索引解析](../idaxfs/linux/idax/native_block.inc) | 按需解析文件到只读来源，合并相邻物理区间。洞、可变区、无效代次或禁用的增量正文不能按该来源映射 | S 仅限制增量正文，A 无此机制。查 `guest_root.resources` 的 kind、来源身份、偏移及代次 |
| [只读 KVM 槽位](../IDAX_sandbox/src/firecracker/idax.rs)与[页描述符](../idaxfs/linux/idax/page_map.c) | 集成 VMM 使用独立的 64 GiB 只读地址区，脱离普通 RAM 导出。平台启动设置 `idax.lazy_memmap=1`，按需注册 2 MiB 子区间，`page_map.expedited_memmap` 默认为 Y | 核对 guest 命令行、VMM 绑定及[平台适配](../IDAX_sandbox/src/guest-platform.inc)。槽位长度不代表驻留量。无来源设备的系统对照使用 A |
| [需求读批处理](../idaxfs/linux/idax/native_cache.c)与[宿主提示](../idaxfs/linux/host-kvm/kvm-source-mapping.patch) | `demand_batch=Y`。KVM 可按已知范围或顺序缺页准备邻页，重缺页可利用保留提示。集成配置要求宿主支持 `KVM_IDAX_SOURCE` | guest 可写参数 `demand_batch=N` 只关闭 guest 批处理。源码 `cache_source_policy=Y` 只缓存收到的策略确认，当前 Firecracker 的 prepare 响应不返回 HUGE 标志，不能据此声称命中大页策略缓存 |
| [私有写与整页覆盖](../idaxfs/linux/idax/native_cache.c) | 普通修改走 ext4 缓冲写到各自的 blk 上层。对齐覆盖完整共享页时，`full_overwrite=Y` 可摘除共享项并让 ext4 跳过旧读。部分改写保留未改字节 | 在带开关的 guest 中核对 `full_overwrite`，设为 N 才会关闭整页路径。默认 `count_writes=N`，开启后读 `write_counts` 的摘除和复制页数 |
| [短读与尾页](../idaxfs/linux/idax/native_read.inc) | `short_read`、`tail_read`、`tail_small_files`、`tail_read_only`、`tail_exec_fallback`、`compact_windows`、`exec_bounded_hints` 默认为 N | 这些只读模块参数需核对 guest 启动值。[QEMU 配置](../idaxfs/linux/qemu/lightweight-features.json)另有开启项，Firecracker 不读取该配置 |

guest 的 `native_cache` 参数位于 `/sys/module/native_cache/parameters/`，只在对应内核含该参数时可用。[native_reclaim.inc](../idaxfs/linux/idax/native_reclaim.inc) 和 [native_sidecar.inc](../idaxfs/linux/idax/native_sidecar.inc) 中存在默认真值，但当前 `native_cache.c` 未包含这两个文件。不要将它们列为 Firecracker 已运行的直接 PFN 释放和 sidecar 索引路径。

### 存储、启动和生命周期

| 机制及源码 | 默认设置 | 回退和可观测证据 |
| --- | --- | --- |
| [进程内控制器](../IDAX_sandbox/src/agentenv/idax.rs)及[合并启动](../IDAX_sandbox/src/agentenv/broker.rs) | `IDAX_BROKER_IMPL=rust`、`IDAX_NATIVE_COMBINED_START=on`、`IDAX_NATIVE_QUEUES=1`。初始化与服务同进程，管道通知就绪 | 合并启动设 `off` 走独立初始化，旧私有复制层恢复也走分步路径。`IDAX_BROKER_READY_POLL=on` 优化轮询分支，管道路径无需轮询。`python` 仅供开发对照，不支持全部新协议 |
| [基底物化](../IDAX_sandbox/src/storage/materialize.rs)、[原位封层](../idaxfs/src/bin/support/native.rs)与[硬链接发布](../IDAX_sandbox/src/agentenv/broker_io.rs) | `IDAX_INCREMENTAL_SEAL=on`。可复用本地基底，封存原正文 inode、切换独立写层并发布新索引。受管不可变来源通过同挂载点硬链接和 FD 租约保留 | 查 `previous_upper`、`sources`、`payload_copy_bytes`、新写层身份和根确认。用旧静态对照才能切换整层复制路径。关主动交接不会关闭这些机制 |
| [选择性压实](../IDAX_sandbox/src/storage/shared_compact.rs) | `IDAX_COMPACT_MODE=auto`、`IDAX_COMPACT_SELECTIVE=on`。正文或节点文件数达到各自 24 的预算，或存活率低于 0.30 的可选来源合计死空间达到 32 MiB，才触发相应整理 | 看 `compaction.plan.reason`、`read_bytes`、`copied_bytes`。模式 `off` 禁用，`force` 强制。仅将 SELECTIVE 设为 `off` 会改用整体后缀策略。压实复制与普通封层正文复制分开计 |
| [退役来源](../IDAX_sandbox/src/guest/native_drain.inc) | `IDAX_RETIRED_BINDINGS=on` 释放无引用旧槽。仍有引用时，`IDAX_BINDING_DRAIN=on` 允许冻结态最多三轮清退，保留仍脏、锁定或固定的页 | 分别设 `off`，核对 `retired_bindings_released`、`pinned_retired_bindings`、`drain_*`。关掉后旧槽位可能持续占用 |
| [Native GC](../IDAX_sandbox/src/agentenv/native_gc.rs)和[镜像 GC](../IDAX_sandbox/scripts/configure.py) | `IDAX_NATIVE_GC=on`，每轮预算 64，间隔 1000 ms。标准镜像缓存 GC 开启，间隔 1800 s，最小年龄 600 s | Native GC 可设 `off`。镜像 GC 查生成的 TOML，旧开发 `--mode` 独立控制。两者处理文件生命周期，均不代表主动回收仍有效的封存来源页 |

### 捕获、RAM 和恢复

| 机制及源码 | 默认设置 | 回退和可观测证据 |
| --- | --- | --- |
| [驻留页交接](../IDAX_sandbox/src/agentenv/broker_capture.rs)和[内核安装](../idaxfs/linux/idax/native_cache.c) | `IDAX_CAPTURE_HANDOFF=on` 且须增量封层。已提交根确认后选择可转换的干净普通页，跳过脏页、写回中、固定页等。之后仍执行空闲页报告 | 用 M 关闭交接。核对 `ranges_calls`、`candidate_pages`、`installed_pages` 和分来源安装数。即使关闭也有少量控制开销。安装页数不能直接折算为宿主净释放 |
| [VSOCK 与 VMM 批量处理](../IDAX_sandbox/src/agentenv/broker_io.rs) | `IDAX_GUEST_REPLY_BATCH=on` 将回复序列化后集中写入。`IDAX_HANDOFF_BATCH=on` 每次最多 1024 条，合并同来源同代次连续或重叠提示，保持一个准备任务与安装重叠 | 各自设 `off`。后者回到 256 条查询与逐条同步准备。查询、安装 RPC 已包含 ioctl，准备耗时可能与安装重叠 |
| [封层门槛](../IDAX_sandbox/src/agentenv/broker_capture.rs)与[元数据同步](../IDAX_sandbox/src/agentenv/broker_io.rs) | `IDAX_HANDOFF_MIN_BYTES=0`，历史 P、Q 曾设为 `1048576`。`IDAX_BUNDLE_BATCH_SYNC=on`，三份文件逐一同步，重命名后统一同步目录 | 看 `handoff_deferred`。门槛回到 0 即取消推迟。批量同步设 `off` 时每文件单独同步目录，三文件共 6 次同步，开启时为 4 次 |
| [暂停后重验](../IDAX_sandbox/src/firecracker/dirty_ranges.inc)和[显式 ZERO](../IDAX_sandbox/scripts/agentenv_p3.py) | `IDAX_RAM_ZEROED=on`。VMM 根据丢弃候选、脏位图和暂停后的页表状态判定。确认零值时用 ZERO 覆盖父层。HOLE 继承父层，无法确认的候选按正文导出 | 核对 `ram-export.json` 的 `zero_pages`、`detected_zero_pages`、`skipped_zero_pages`。设 `off` 保留正文，也使额外打包失效。不同 VMM 版本的判定细节需分开核对 |
| [额外整页零值打包](../IDAX_sandbox/src/storage/ram_pack.rs) | `IDAX_RAM_PACK_ZERO=off`。历史 Z、Q 对已读入导出缓冲的完整 4 KiB 零页额外编码，片段保留原字节 | 常规配置保持关闭。核对最终 RAM 层字节和索引，VMM 已识别的 ZERO 数量无法单独说明额外打包命中 |
| [恢复预填与重连](../IDAX_sandbox/src/agentenv/broker.rs) | `IDAX_RESTORE_PREFAULT_BYTES=131072` 是每台 VM 的同步预填上限。`IDAX_VSOCK_RECONNECT=fast` 对重连握手和状态查询共享单次截止时间 | 预算改为 0 仍恢复来源、提示和窗口。查 `restore-ready` 的 `budget_bytes` 与 `prefault_bytes`。改为 `legacy` 回退重连策略。恢复必须确认冻结事务、根代次和解冻结果 |
