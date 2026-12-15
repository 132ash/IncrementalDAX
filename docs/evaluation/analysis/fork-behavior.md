# 分叉时机与中间结果复用

**九张冻结图里，只有 HF 的三个切点能把已复制的权重传给后继。** 另外九个切点都早于各自任务的首次主要写入。三张 GRPO 图各自冷启四路，没有分叉，可用来检查同一套系统在无快照时的差异。

[主报告中的切点与后继访问](../results/FAIR-RESULTS.md#切点与后继访问) · [逐轮切点明细](../results/fair-cuts.csv) · [冻结计划](../../../evaluation/ablation/plan.csv) · [提取脚本](../../../evaluation/ablation/analysis/fork_timing.py)

## 一次写入在哪些路径可共享

`r2@5` 表示第 2 路的第 5 轮工具执行完毕后保存。切点当轮完成的写入属于公共前缀。此后某一路的修改只能由它后续保存的快照传给下游，先前分出的兄弟路仍保留原来的版本。

HF 的离线 TVCache 图展示了这种区别。两次复制都从镜像内的离线输入读取权重，写入相同的目标路径。按产生权重的工具事件区分版本，可以看出各自的继承范围。

```text
r1@2  已检查输入，尚未复制权重
├─ r1 第 4 轮复制（e24）→ r1@6 → r1、r3 使用这一版
└─ r2 第 5 轮复制（e94）→ r2@5 → r2、r4 使用另一版
```

HF BPO 则在第 2 轮复制权重后立即保存。主路完成终验并回收后，三个子路才从这一份快照并发恢复。四路都能继承同一次写入，但主路与子路的访问时间不会重叠。

## HF 的内存收益和父路生命周期

**HF TVCache 的两次写后保存合计少了 1,021.69 MiB 普通 guest 权重缓存，其中约一半来自初始镜像里的源文件。** 同一批回放中宿主峰值平均下降 1.799 GiB。前者按保存事件累计，后者是整图同时驻留的高水位差，两者不能相加或直接相减。

[24 个保存点](hf-memory.csv)覆盖 A、S、C 在 HF TVCache 和 HF BPO 的两轮回放。以下页数依据保留的 16 个 S、C 内存层离线提取，A 只核验进程、设备与宿主读数。未改动[原始计时和峰值](../results/fair-metrics.csv)。

### 两个文件各占了多少页

输入的[模型权重](../../../evaluation/workloads/tasks/hf-model-inference/manifest.json)长 267,832,558 B，含 65,388 个互不相同的完整 4 KiB 页（255.42 MiB）和 3,310 B 尾部。源文件和目标文件两轮的计数一致，下表用“普通缓存页数 / IDAX 共享映射覆盖页数”表示。最后一列包含其他文件，若两轮不同则分别列出。TVCache 的写前切点尚无目标文件，源文件计数均为零。

| 写后切点 | S 源文件 | S 目标文件 | C 源文件 | C 目标文件 | C 本次所有文件交接页数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| TVCache r2@5 | 65,389 / 0 | 65,389 / 0 | 1 / 65,388 | 1 / 65,388 | 131,592 |
| TVCache r1@6 | 65,389 / 0 | 65,389 / 0 | 1 / 65,388 | 1 / 65,388 | 131,576 |
| BPO r1@2 | 65,389 / 0 | 65,389 / 0 | 65,389 / 0 | 1 / 65,388 | 66,694、66,439 |

只计新生成的两个目标版本可得 510.84 MiB。S 允许映射初始基底，但读过的源文件仍可能存在普通缓存中。[C 在保存前枚举驻留范围并交接](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L30-L110)，[内核将符合条件的普通页替换为来源映射](../../../idaxfs/linux/idax/native_cache.c#L1412-L1468)。在两个 TVCache 切点，源文件各多贡献了 255.42 MiB。每个切点两文件合计覆盖 130,776 页，相当于该次交接总量的 99.4%。同一源文件在两个父 VM 分别计数，两个目标版本独立产生。这里没有按内容合并两棵子树的目标文件。

TVCache 在保存前执行复制和 `cmp`，BPO 在复制后检查长度，到保存后才做文件比对。两图源文件的交接情况确有差别。现有记录缺少逐系统调用的缓存路径，尚无法把差异归因于 `cmp`。

### 宿主的 1.799 GiB 差额

按 S、C 各自的事件对齐，取两轮均值，单位 GiB。保存前取前一条宿主采样，恢复后取该切点最后一个直接子路就绪后的首条采样。每次回放的最大采样值和内核峰值单独统计。差额按未舍入值计算。

| HF TVCache 观测 | S | C | S − C |
| --- | ---: | ---: | ---: |
| 首次写后保存 r2@5 前 | 2.962 | 3.005 | −0.042 |
| r4 从 r2@5 恢复后 | 4.020 | 3.571 | 0.449 |
| r3 从 r1@6 恢复后，四路都已启动 | 6.063 | 4.881 | 1.182 |
| 最高采样的 `memory.current` | 8.858 | 7.071 | 1.787 |
| 同一采样的 `anon` | 3.202 | 2.147 | 1.055 |
| 同一采样的 `file` | 5.521 | 4.789 | 0.732 |
| 内核 `memory.peak` | 8.874 | 7.075 | 1.799 |

普通 guest 文件页可占用父 VMM 的宿主匿名内存。交接和空闲页报告使这部分内存有机会释放。匿名页差额与两个父路合计的缓存变化量接近，但还包含其他 guest 内存和并发分支活动。宿主 `file` 还可能包括快照文件、恢复用 ublk 设备页缓存、IDAX 来源及预读。其子项 `file_mapped` 仅相差约 102 MiB，不能再与 `file` 相加。没有峰值时逐设备、逐文件的驻留记录，无法把 0.732 GiB 全部分给权重。每组只有两轮，采样也未必恰好命中内核峰值。

**RAM 层写出的正文没有缩小。** TVCache 三次保存每轮合计均值为 S 2,062.31 MiB、C 2,072.51 MiB。只看两次写后保存，以正文实际存储的全零页合计从 275.78 MiB 增至 1,063.76 MiB，已排除无正文的 ZERO 记录。[跳过正文的条件](../../../IDAX_sandbox/src/firecracker/dirty_ranges.inc#L32-L40)还涉及丢弃记录、脏位和页表状态。C 在 r2@5 和 r1@6 的正文里分别仍有平均 132.90 和 123.46 MiB 与权重完整页相同，但这些匹配页的 guest `mapping` 和引用计数都为零。按字节搜索会把这些残留内容计入活跃缓存。

### AgentENV 怎样共享 RAM

[锁定版的接口说明](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/docs/src/concepts/sandboxes/working.md#L100-L134)和[实现](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/src/sandbox/firecracker/sandbox.rs#L380-L448)都规定，保存期间短暂停顿，完成后原地恢复父 VM。原生 `fork(count=N)` 只捕获一次，父路先继续运行，子路用同一份捕获状态启动。[从同一快照恢复的子路共用只读内存 ublk 设备](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/docs/src/internals/architecture.md#L126-L132)，干净页按需共享，写入后各自 CoW。父 VM 不会自动从刚保存的快照重启。若父路保留新写的私有页，子路又读入对应的后备页，宿主可以同时驻留两份。实际份数还受缺页、祖先映射、回收和后续写入影响。

[本次回放](../../../evaluation/rollout/runtime.py#L167-L216)用 `snapshot create` 和 `start <snapshot>` 分开调度，`rm` 是单独事件。父路生命周期与原版一致。持久快照与原生 `fork` 使用的捕获模式不同，时延不能直接互换。24 个保存点前后父 VMM 的 PID 与启动时刻均未变。

| 每次回放 | 设备日志与后继 | 父路何时退出 |
| --- | --- | --- |
| HF TVCache | 3 个不同快照分别创建设备，各恢复 1 个直接子路 | 每个父路都在对应子路就绪后退出，四路有并发窗口 |
| HF BPO | 1 个快照创建 1 个设备，3 个子路共享 | 父路继续完成终验，在首个子路开始恢复前退出 |

BPO 同时具备较少的权重交接和较强的子路 RAM 共享机会。S 到 C 峰值只下降约 0.104 GiB（2.7%）。两张图还有命令和时序差别，无法据此单独估计父路存活的影响。

### 父路退出后从同一快照恢复

建议保留原版父路续跑作主基线。在 HF TVCache 上给 A、S、C 同时增加一组对照，每次保存后退出当前父 VM，从该切点恢复两个 VM，分别执行原父路后缀和原子路后缀。仍是四条逻辑路径，三个局部快照，恢复次数从 3 增至 6。若只替换两个写后切点则为 5 次。现有 BPO 在父路退出前就执行完了父路后缀，不能替代这一对照。

同点恢复能让两个后继共享同一份干净 RAM 后备。两棵子树仍分别从各自的快照恢复，独立复制的目标文件也保持独立。假设两个切点的目标页均已缓存且后续只读，同点恢复下每棵子树理论上只需要一份目标页。仅看这部分，S 和 C 都有机会做到两棵子树合计约 511 MiB。应在同一调度下比较 S 与 C，分别报告整图峰值、GiB·s、墙钟，以及两路读完同一范围后的实际驻留，计入回收、重连、缺页及首次工具开销。这个调度尚未实测。

父路存活和是否共享物理页可以独立设计。[Yucca §4.3–4.4](https://arxiv.org/pdf/2612.14394#page=6) 通过转移页所有权和失效旧映射让父 VM 原地续跑并与快照共享原页，依赖定制的 YuccaFS 和 KVM 支持。全恢复只能检验同点共享机会，无法代表这类机制的延迟。[Linux KSM](https://docs.kernel.org/admin-guide/mm/ksm.html#overview) 在符合条件的匿名页间按内容合并，无法直接合并父 VM 的匿名页和恢复设备的文件缓存。

### XFS reflink 能省掉哪一步

[DeltaBox §4.1](https://arxiv.org/pdf/2605.22781#page=7) 让 OverlayFS 首次改写旧层文件时通过 XFS reflink 共享未修改块。[图 9](https://arxiv.org/pdf/2605.22781#page=12)测量写 I/O。HF 则在 guest 里显式 `cp` 新文件，再用 `cmp` 读取两份内容。正式 HF TVCache 的 S 和 C 两轮 `snapshot_copy_bytes`、`fork_copy_bytes` 和 `compact_copy_bytes` 都是 0，给宿主快照文件加 reflink 触及不到这次复制。

2026-12-15 在独立 QEMU/KVM 虚拟机中以同一权重做普通 XFS 测试。guest 运行 Linux 6.19.9-idax-asb-host 和 GNU cp 9.4，配置 2 vCPU、3 GiB RAM，XFS 开启 reflink。每次先只驱逐源文件并核验零驻留，目标不存在。下列页数均为 4 KiB 页，正反顺序各执行一次，计数一致。

| 复制方式 | 源与目标磁盘范围 | 复制后源 / 目标驻留 | 比对后源 / 目标驻留 | 比对后不同 guest 物理页 |
| --- | --- | ---: | ---: | ---: |
| `cp --reflink=never` | 独立 | 65,389 / 65,389 | 65,389 / 65,389 | 130,778 |
| `cp --reflink=always` | 共享 | 0 / 0 | 65,389 / 65,389 | 130,778 |
| 默认 `cp` | 共享 | 0 / 0 | 65,389 / 65,389 | 130,778 |

后两种方式的 [`FICLONE`](https://man7.org/linux/man-pages/man2/ioctl_ficlone.2.html) 均成功。`filefrag` 显示两个文件指向相同物理区间且标有 `shared`。用 `mincore` 核验 `cmp` 后已经全部驻留，再建立只读映射并按 guest PFN 去重。普通 XFS 省去了复制正文的工作，两份文件在比对后仍占 510.85 MiB。该数字只包含两个文件的普通 guest 缓存，未运行 IDAX、AgentENV 或 DeltaBox，无法据此预测整图宿主峰值。

[原始输出](hf-reflink.txt) · [独立脚本](../../../evaluation/ablation/probes/hf-reflink.sh) · [驻留和物理页计数](../../../evaluation/ablation/probes/hf-reflink.c)。在保留输入的 cpu-15 上从仓库根目录执行 `evaluation/ablation/probes/hf-reflink.sh`。脚本使用临时磁盘和独立 guest，不修改正式批次。

更强的 Static-DAX 可以尝试让两个 inode 的克隆区间都指向同一不可变基底与偏移，写入时分离。这可能大幅缩小纯复制任务的差距。当前 [IDAX 只接受 ext4](../../../idaxfs/linux/idax/native_catalog.inc#L575)。在移植前，更直接的对照是按[原任务](../../../evaluation/workloads/tasks/hf-model-inference/prompt.json#L5)从 guest 外流式输入相同权重，替换[预置文件](../../../evaluation/workloads/tasks/hf-model-inference/manifest.json#L88-L94)和本地拷贝，校验摘要，保留切点与后续加载。这样可以单独考察只有新目标、没有可克隆源文件的情形。

### 复查和下一步对照

在保留原始批次、输入和运行目录的主机上，从仓库根目录运行以下命令。读取受限的快照需要相应权限。脚本只导出标识、事件时间和计数，不导出 RAM 内容或内核地址。

```bash
set -o pipefail
sudo -n /usr/bin/python3 -B -m evaluation.ablation.analysis.hf_memory | cmp - docs/evaluation/analysis/hf-memory.csv
```

[提取脚本](../../../evaluation/ablation/analysis/hf_memory.py)按保存日志的时间窗和原始修改时间关联内存层，检查 SHA-256、LSMT 索引和 guest 内核版本。解析只适用于本批 8 GiB 集成内核镜像。源和目标 inode 分别为 34681 和 98314。按该构建的结构偏移读取 [`nrpages` 和 `nr_shared`](../../../idaxfs/linux/idax/native_cache.c#L287-L292)，用完整权重页内容、文件偏移、`struct page.mapping` 和引用计数交叉核验。共享计数衡量逻辑覆盖量，未测量跨 VM 物理页重合。

按 `run_id`、`snapshot_id` 与[切点表](../results/fair-cuts.csv)关联。`*_ns` 为相对回放起点的纳秒，`before`、`saved`、`restored` 三组宿主读数为字节，页计数以 4 KiB 为单位。空值表示未解析或文件尚不存在。`parent_vmm` 为 PID 与进程启动时钟计数。

若要拆分主动交接和增量映射的贡献，还可增加仅交接基底、允许增量映射但关闭交接两组。前者需调整 [broker 配置限制](../../../IDAX_sandbox/src/agentenv/broker.rs#L266-L277)、[实验配置](../../../evaluation/rollout/backends.py#L97-L99)和[回执审计](../../../evaluation/rollout/vm/dax_evidence.py#L242-L249)，验证没有交接增量来源。[交接条件中的 incremental](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L202-L234) 指 S 和 C 都开启的存储封层，保留这一条件即可。

## 现有轨迹里分叉有多早

### 三个真实任务的六张有快照执行图

下表按冻结图计数。每列按切点顺序对应，轮数从冷根开始，包含继承的工具轮次。四组和两轮重复使用相同切点，不增加独立样本数。

| 场景 | 切点 | 父路首次主要写入轮次 | 切点分类 |
| --- | --- | --- | --- |
| HF BPO | r1@2 | 2 | 写后 |
| HF TVCache | r1@2、r1@6、r2@5 | 4、4、5 | 写前、写后、写后 |
| C4 BPO | r1@2 | 6 | 写前 |
| C4 TVCache | r1@1、r1@3、r3@4 | 4、4、5 | 均为写前 |
| Xarray BPO | r1@2 | 12 | 写前 |
| Xarray TVCache | r1@1、r1@5、r2@9 | 13、13、11 | 均为写前 |

HF 以复制权重为标记。C4 取首次创建 `pyproject.toml`，早于大规模分片输出。Xarray 取首次成功修改源码，排除三次找不到 `apply_patch` 的尝试。写前切点仍可能包含解释器缓存、Git 和文件系统元数据等写入。

三组 BPO 的前两轮与 [dag4.json](../../../evaluation/workloads/profiles/v2/dag4.json) 中的指引逐字一致，只有 HF 要求复制权重。离线 TVCache 根据完整的 GRPO 历史选择可共用的前缀，允许其中包含离线资源复制。因此，三个写后切点与任务和前缀选择有关，不能据此估计线上命中率。

### 19 项任务的线性记录

[公开与历史轨迹调查](trace-opportunities.md)按命令寻找跨步骤的生成与使用。脚本内部的模型加载可能漏检，路径相同也不能保证文件版本相同。这些记录用于筛选有复用机会的工作流，不参与本轮四组配对。

## 如何读逐轮明细

[切点 CSV](../results/fair-cuts.csv) 每行对应一次回放中的一个切点。先按 `batch`、`events_sha256`、`scenario`、`round` 和 `cut` 配对，再比较各组。整图峰值和内存积分不能拆分为各切点的独立贡献。

| 要核对的内容 | 字段与计量口径 |
| --- | --- |
| 切点前是否写完 | `before_task_write` 为真表示写前。`first_task_write_events` 依次列出父路和直接子路的首次主要写入事件。 |
| 新增了多少有效数据 | S、C 的 `new_source_identities` 按设备号和 inode 区分来源。相对该 VM 上一次封层或恢复的根版本，`new_sources` 统计新出现的来源，`new_source_live_bytes` 统计这些来源仍被索引引用的字节。首次封层以初始基底为参照。压实复制量另列在 `compact_copy_bytes`。 |
| 保存前清理了多少 | A-drop 的 `rpc_ns`、`sync_ns`、`drop_ns`、`gap_ns` 分别是控制、同步、回收和发起快照前的间隔。`before_sync`、`after_sync`、`after_drop` 各保留五项 guest 内存读数。其余配置留空。 |
| 交接了多少页 | `installed_pages` 是本次保存实际安装的页数，可能包含旧来源。S 只允许映射初始基底且关闭主动交接。C 同时开启增量映射和主动交接。两组都保留存储与 RAM 写时复制。 |
| 恢复后首条工具做了多少 I/O | `first_tool_events`、`first_tool_ns`、`first_tool_root_read_bytes` 和 `first_tool_root_write_bytes` 按 `children` 顺序用竖线分隔。读写量取各子路根盘计数器之差，包括预读和后台流量，无法定位到权重文件。 |

### HF 的后继访问与时间重叠

`hf_version_groups` 按复制事件列出所有继承路径。`hf_inherited_readers` 只列在切点后有相关访问迹象的父路和直接子路。下游再次分叉产生的访问由相应的新切点记录。对写前切点，后继独立复制的权重不算从该切点继承。

`hf_proxy_windows` 为每段窗口记录分支、复制事件、操作、起止事件和相对回放起点的纳秒时间。提取脚本识别以下命令。

- `load` 和 `compare_load` 覆盖从目标目录加载模型的整条工具命令，后者还包括文件比对。只检查配置、导入依赖或写入服务脚本不计作加载。
- `service` 从后台服务启动命令开始，到相应的就绪检查命令结束。HF BPO 的 `e79` 使用 `curl --fail` 等待 HTTP 404，无法据此确认就绪。失败的工具和终验分别列在 `hf_failed_tool_events`、`hf_failed_verifiers`，不计入重叠。
- `verify` 覆盖调用本地模型加载检查的完整终验，包括其余测试和 guest 核验开销。

`hf_same_version_overlap_ns` 统计至少两路同时处于同一版本相关窗口内的总时长，三路同时活跃的时段也只计一次。`hf_different_version_overlap_ns` 记录不同版本之间的重叠。两者均允许工具与终验交叠。`hf_tool_overlap_ns` 与 `hf_verify_overlap_ns` 分别要求至少两路处于工具窗口或终验窗口，不区分版本，不能相加还原同版本重叠。

这些窗口包含启动和等待时间，只能说明可能同时使用同一版本。文件的实际读取时刻、读取偏移、驻留时间和跨 VM 物理页共享都无法从这些窗口、来源 inode 或整组峰值推断。S 与 C 的差值反映增量映射和主动交接的合计效果。
