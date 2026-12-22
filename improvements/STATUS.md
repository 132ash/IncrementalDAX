# IDAX 优化生效清单

2026-12-22 · [候选论文主线](../docs/design/09-late-block-binding.md) · [现有架构](../docs/design/08-paper-narrative.md) · [版本回收计划](version-reclamation/PLAN.md) · [文件生命周期验收](file-lifecycle/results/ACCEPTANCE.md) · [写回与交接验收](handoff/results/ACCEPTANCE.md) · [实验开关读回](handoff/results/receipts.csv) · [历史关键对照](evidence/README.md)

**常规集成的默认路径是 C。** 基底和合格增量内容可读共享，修改使用私有 ext4/blk 路径，冻结写回、增量封层，再主动安装 DAX。常规入口没有自动切换为 TB。执行实验时还要核对构建、后端、环境和 guest 的实际开关。

**[标准 KVM 裸机阶段](standard-kvm/results/ACCEPTANCE.md)功能通过，性能未达标。** 重启后核实原宿主 `6.19.9+`。此机使用 `evaluation/run.sh init BATCH --host-source off`，对应 B 的 `unpatched-host/integrated`。定制宿主 K 用同一构建显式 on。Xarray、Ruff 均为零录制等待。O 通过映射读、Xarray 整图和 FORK，未通过顺序读、打乱读和 Ruff 两项。[三轮对照](standard-kvm/results/RESULTS.md) · [运行与复算](standard-kvm/results/AFTER.md)

**[标准 KVM 候选](../evaluation/setup/README.md#标准-kvm-候选)均须显式选择。** O 用 `--standard-restore both` 和 `standard-kvm-restore/integrated`，每 VM 仍为 128 KiB 恢复预算。`--standard-kvm` 仅供[拆分验证](standard-kvm/results/SCREENING.md)，其中早期 hints 不建议部署。`--standard-cold file` 与 `near` 只做[冷映射小样](standard-kvm/results/COLD.md)，不进入正式三轮。未改变常规 C、启动项或全局缓存策略。

**[追加候选 N](standard-kvm/results/NEXT.md)只用于筛选。** `--standard-fast fastlookup` 选择 `standard-kvm-fast/integrated`，合并 guest 单页解析，在恢复范围已合并且最长段足够时简化选页。单项开关 `lookup`、`stream`、`restore` 用于拆分，`faststream`、`full` 为未上机组合。短段过滤不进入 N。回退仍用 B。
**[AgentENV 同机对照](standard-kvm/results/PARITY.md)尚未通过全部性能指标。** `--standard-sequential` 限制单页解析，`--standard-sparse` 缩小页表读取范围，`--standard-ahead` 对已接纳的范围预读，`--standard-report` 跳过完整已报告链表。`--standard-combined buffered` 合并上述策略并按字扫描脏图，只有显式 buffered 改用 RAM 快照下层缓冲读取。均为[独立实验安装](../evaluation/setup/README.md#同机读写与保存恢复)，不替换常规 C 或原宿主回退 B，不自动启动整图。

**[等待优化](standard-kvm/results/TUNING.md)仅用于显式实验。** `--standard-tuned buffered` 使用 `standard-kvm-tuned/integrated`，保留 combined 的 guest，组合 local、keyboard、publish。后两种独立试验 window 与 base 因回退风险未纳入。单项入口和构建见[清单](../evaluation/setup/README.md#同机读写与保存恢复)。仅 publish 与 tuned 给 server 开启 RAM 文件并行回读，常规运行不变。DAX 核验统一使用固定文件描述符复核身份。同机默认回退仍用 B。

[分段定位](standard-kvm/results/SPLIT.md)之后的[新筛选](standard-kvm/results/SPRINT.md)使用 `--standard-{lean,quick,swift,slim,holes,placement} buffered`。六份安装均在 `standard-kvm-名称/integrated`。slim 两轮冷启动与 AgentENV 相近，连续写和增量保存超限。holes 只覆盖显式 ZERO，placement 减少来源碎片但有启动长尾。均为显式实验，未晋级或改默认。

[父 VM 等待](standard-kvm/results/PARENT.md)的 `--standard-handoff buffered` 和 `--standard-handoff-placement buffered` 对应`standard-kvm-handoff/integrated` 和 `standard-kvm-handoff-placement/integrated` 两份[独立安装](../evaluation/setup/README.md#父机首次交接)。只对已有只读基底提示，前者相对 slim 消除了本批半秒以上长尾。读写和 C/R 保护项未全部通过，仍为显式实验。上次单槽按需后备和原位提交已撤销。

[冷启动与冻结](standard-kvm/results/LIFECYCLE.md)在 handoff 上显式追加 `--guest-expedited` 测试 guest RCU。独立服务 `--standard-wake buffered` 使用 `standard-kvm-wake/integrated`，把不可变镜像层的写回提交移到首次原生转换前，缓冲 broker 的 JSON 读写。测量组合为 `--standard-wake buffered --guest-expedited`。未改常规集成配置或宿主内核。[构建与开关](../evaluation/setup/README.md#冷启动和冻结)
[制备与启动分开测量](standard-kvm/results/ACCEPTANCE.md#已制备镜像的冷启动复核)后仍见长尾。未启用新增写回策略，未运行真实图。

**[宿主 KVM 扩展验证](unpatched-host/results/ACCEPTANCE.md)通过功能验收，保留常规 C 的 `KVM_IDAX_SOURCE` 要求。** 独立构建 `unpatched-host/integrated` 只在 `evaluation/run.sh init BATCH --host-source on` 或 `off` 时选用。off 从准备开始跳过全部私有调用，保留只读绑定、版本检查、交接和标准预填。原版 6.19.9 嵌套宿主可恢复并共享。同机关闭的整图配对比值中位数为 Django 1.040、Ruff 1.004，恢复为 1.135、0.852。Django 未满足逐对门槛。全部宿主补丁的同层性能差距未测。已有 `--allow-unpatched-host` 仍只允许接口缺失。[构建](../evaluation/setup/README.md#宿主-kvm-接口实验) · [原计划](unpatched-host/PLAN.md) · [缺页与恢复复核](unpatched-host/results/REVIEW.md)

**[Shale 对照实验](shale-comparison/results/ACCEPTANCE.md)只通过部分机制核验。** 常规 C 和构建不变。[显式文件诊断](../evaluation/file_io/README.md)用 `opt19-next/integrated` 加独立 `file_rq.ko` 与 `count_writes=Y`，仅先读后改的一路关闭 `full_overwrite`。M、S 只用于 64 MiB 单页对照。标准 virtio-pmem 与 guest OverlayFS 单独运行。未新增回放后端。[仓内稀疏文件原型](../evaluation/shale/README.md)限机制核对，完整 Shale 与 Shale-blk 的同机性能仍待验证。[原计划](shale-comparison/PLAN.md)

**[首次写回前引用历史正文](history-reuse/results/ACCEPTANCE.md)仅通过离线候选验证。** `opt19-next/integrated` 的 C 保持普通缓存与正常写回。Ruff 同图 `--trace-writers` 和 `--trace-branches` 两批独立核账，后者可在分配前用[已见摘要定位候选](history-reuse/results/SEARCH.md)。[扩大已取清单的查询范围](history-reuse/results/FOLLOWUP.md)后，文件分组未显示稳定的覆盖优势。尚无[历史引用提交](history-reuse/results/PROTOCOL.md)、少传、少写、少占或加速证据。无新增构建或开关，`--late-binding` 仍是独立实验。[本轮探索原文](history-reuse/EXPLORATION.md)

**[历史版本复用第一轮](history-reuse/archive/README.md)已归档。** [离线验收](history-reuse/archive/ACCEPTANCE.md)使用 `opt19-next/integrated` 常规 C 的历史回执。Ruff 的封层匹配主要来自评分，尚未验证按引用发布、实际回收或加速。[原计划](history-reuse/PLAN.md) · [原方案](history-reuse/OPTIMIZATION.md) · [历史子阶段精简](evidence/results/ACCEPTANCE.md#历史子阶段精简)

**[分叉后重新共享](post-fork-sharing/PLAN.md)只开放[显式诊断](../evaluation/README.md#分叉后的内容重叠)。** 常规 `opt19-next/integrated` 的 C 整图回放可用 `--trace-content` 查封存正文，用 `--trace-writers` 和同内核 `writers.ko` 关联写入、评分后页表与后继读，或用 [`--trace-branches`](../evaluation/README.md#未保存的同父分支) 和 `branches.ko` 查未保存分支的写入和写回摘要。三者互斥，默认关闭，均会扰动缓存和时间。Ruff BPO 在终验前已有 293.16 MiB 仅页匹配的写回候选，尚无相应的物理节省证据。未启用去重、提前发布或新的 KVM 接口。[多图判断](post-fork-sharing/results/BRANCHES.md) · [写入者与窗口](post-fork-sharing/results/WRITERS.md) · [诊断验收](post-fork-sharing/results/ACCEPTANCE.md)

**[延迟块绑定与按引用写回](late-block-binding/PLAN.md)未完成机制验收。工作树有独立实验入口 `--late-binding`，不属于常规 C。** [历史 W 的起点复算](late-block-binding/results/BASELINE.md)确认 Django 首个保存点有 1,001 个写满的延迟分配页被直接后继重读。现有 `ownership` 只诊断普通写回。新阶段允许预先提供宿主文件支撑的私有页池，需另证原后备连续性和整图净收益。

**[版本回收](version-reclamation/results/ACCEPTANCE.md)只在独立构建开放。** [实验入口](../evaluation/README.md#版本回收)使用 `version-reclamation/integrated`（`5068bcf03335…`）和 C。普通批次保持既有路径。实验 T 的 `discard_handoff` 只处理旧 RAM 页。

| init 参数 | 实际策略 | 范围 |
| --- | --- | --- |
| `--versions off` | 工作盘不公布释放能力，保留 auto | 同构建关闭组 |
| `--versions discard` | `IDAX_BLOCK_DISCARD=on`，工具盘按能力挂载，逐根压实 | 可单测授权和压实代价 |
| `--versions defer` | 增加 `IDAX_COMPACT_DEFER=on` | 仅对照，推迟一代仍重复搬迁 |
| `--versions reuse` | 在释放上设置本批独占 `IDAX_COMPACT_REUSE_DIR`，关闭推迟 | Ruff 两轮相对逐根少读 46.43% 和 46.44%。单来源整页复用，失配走原压实。未确认到期总量和内存稳定改善 |

**文件生命周期验证部分通过，保留 C 和 Native GC 默认配置。** [Ruff 多代回放](file-lifecycle/results/ACCEPTANCE.md)覆盖 5 代、8 次保存，未达到 8 代门槛。C 无压实或封层正文复制。[短片段](file-lifecycle/results/devices.csv)中 guest 的 DISCARD 上限为 0，不能因 ext4 标记空闲就删除映射。[同预算离线分组](file-lifecycle/results/groups.csv)中，按块与按文件都没有增加整组退出。未上线文件分组、跨根推迟搬迁或新的覆盖写策略。

[显式诊断](../evaluation/README.md#文件生命周期)适用于 opt19-next 和版本回收实验构建的 C。后者还记录原生写与释放顺序。整图 `--trace-sources` 保存索引和发布链接信息，`--trace-layout` 还读取冻结 ext4 元数据并核对本批后备。两者默认关闭，均与 `--reclaim` 互斥。短片段 `lifecycle` 开启逐页探针和写计数，保留正常缓冲写、写回与主动安装。它不启用 W 或 T。构建方法见[探针说明](../evaluation/setup/README.md)，历史 Django PATR 和 Ruff BPO 结果见[整图复核](file-lifecycle/results/BASELINE.md)。

## 哪些配置仍使用

| 组 | 生效范围 | 目的与结论 |
| --- | --- | --- |
| A | 上游 AgentENV + OverlayBD 对照，在线采样固定使用 A | 6.18 内核、Unsafe。与集成组只比较同机可恢复成本，断电语义未知 |
| S | 手选，仅基底 DAX，保持增量封层与父 RAM CoW | 隔离增量读映射的效果 |
| M | 手选，允许合格增量按需 DAX，关主动交接 | 大图 Ruff 在等额录制等待下相对 S 宿主读量减少 52.50%。作为评估主动交接是否值得的基线 |
| C | 常规集成默认，在 M 上加全量主动交接 | 同一 Ruff 大图比 M 多花 31.87% 创建时间。评估开销时保留 C 对照 |
| R / W | 仅实验构建。`handoff_mode` 默认 0，1 首次修改登记，2 再复用有效写回提示。定版 W 还启用紧凑传输 | [受控图](evidence/controls.csv)四次创建 W 比 C 快 18.60%，仍比 M 慢 13.98%。正式真实片段的提示复用次数很少 |
| T | 在 W 上显式设置 `discard_handoff=Y`，默认关闭 | DAX 安装成功后暂持旧页，同步通知 VMM，暂停后重验。Django 单项检查的 1,315 页重复正文由 5.14 MiB 降至 0。Ruff 组合版正式交接中的定向等待为 1.08 s |
| B | 在 W 上显式设置 guest `vm.dirty_background_bytes=100663296`，取代默认 10% 后台水位 | Ruff 单项诊断中冻结内少写 791.93 MiB，前后合计多写 44.07 MiB。适用于重写入候选，保留独立开关 |
| TB | 实验套件定版组，组合 T 和 B | 相对 W，Django / Ruff 两次完整创建合计下降 20.44% / 17.80%，整图墙钟下降 1.96% / 1.48%。Django 的 RAM 新增反升 0.74%，Ruff 的内存积分上升 5.64% |
| D | [历史计划](page-cache-ownership/README.md)，无可用开关 | [普通写回路径](page-cache-ownership/results/EXT4.md)未找到可独占撤写的窗口。现行 T 需要成功写回和 DAX 安装 |

每个正式组仅一份有效记录。上述大图、受控图、诊断和真实片段分开解释。TB 采用了不同的写回时机与安装页集合，整体差值不能按单项拆分。详见[逐切点结果](handoff/results/cuts.csv)与[未覆盖项](handoff/results/ACCEPTANCE.md)。

## 如何确认生效

1. [构建选择](../evaluation/workloads/runner/vm/target.py)区分常规安装和实验安装。当前实验目标设置 `fair=true`、`branching_zero=true`、`optimization_build="opt19-next"`。A 用 `build/fair/upstream`，其余组用同一实验集成构建。`opt19-next` 的 VMM 含额外 MMIO 和位图，关 T 后仍有这部分代码。
2. [后端](../evaluation/workloads/runner/backends.py)决定 S / M / C，实验中 W / T / B / TB 均由 C 加[显式选项](../evaluation/checkpoint/run.py)构成。统一入口 `suite` 的第五组是 TB。全图 `replay` 只接受 A、S、M、C。早期 A-drop、P、Z、Q 和只换内核的后端已退出注册表。
3. 核对 [receipts](handoff/results/receipts.csv) 的构建摘要、镜像、反馈、compact 和 dirty 参数，再看 [guest](handoff/results/guest.csv) 的开关及链末计数。`reuse` 表示实际复用，`missed` 表示未登记尝试次数。能力可用或设置开关均不能直接当作命中。
4. [实测取舍](evidence/README.md)中仍属可选的策略包括空闲回收、脏区间细分、紧凑传输、交接时间预算、流式 RAM 摘要、额外零值打包与预同步。空闲回收在早期 Ruff 降低平均内存 11.98%，首工具 P95 增加 1.59 s。整页覆盖保留原默认，受控试验少复制 83.34 MiB，含同步的总时间未见改善。试过的尾页过滤、变更 inode 提示和连续区间门槛缺少稳定整体收益，已移除对应试验脚本。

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
