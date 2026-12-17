# IDAX 优化生效清单

2026-12-17 · [当前应用实验](handoff/results/ACCEPTANCE.md) · [实验开关读回](handoff/results/receipts.csv) · [历史关键对照](evidence/README.md)

**常规集成的默认路径是 C。** 基底和合格增量内容可读共享，修改使用私有 ext4/blk 路径，冻结写回、增量封层，再主动安装 DAX。常规入口没有自动切换为 TB。执行实验时还要核对构建、后端、环境和 guest 的实际开关。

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
| D | [计划阶段](page-cache-ownership/README.md)，无可用开关 | 先验证写后原页持有，再验证同页免写回。现行 T 需要成功写回和 DAX 安装 |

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
