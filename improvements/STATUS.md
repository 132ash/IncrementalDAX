# IDAX 构建与生效开关

新 IDAX 批次用[默认构建](../evaluation/setup/README.md#idax-默认配置)，[test1-e2e](../evaluation/test1-e2e/README.md) 已登记的正式三组仍用[清除版构建](../evaluation/setup/README.md#test1-e2e-的构建和制备)。`evaluation/run.sh e2e verify c4` 在仓内核对 C4 三图、BPO 三组成本与 PaTR 首差。`evaluation/run.sh e2e verify maven` 核对 Maven 主表和文件页表。按[改动范围](../evaluation/workloads/README.md#测试分工)选择离线检查。公共采样与回放用 `evaluation/run.sh test rollout`，跨历史阶段核对用 `evaluation/run.sh test history`。

[阶段索引](README.md) · [目录对照](REFERENCES.md#一级目录合并) · [历史机制与批次](rollouts/README.md) · [工程验证](current/results/ACCEPTANCE.md) · [受控 GPT 测试](rollouts/controlled/gpt/README.md) · [构建与环境](../evaluation/setup/README.md) · [当前回放命令](../evaluation/workloads/REPLAY.md) · [历史来源](REFERENCES.md)

[轨迹与冻结图](../evaluation/workloads/trajectories/README.md)现可用 `evaluation/run.sh corpus verify` 离线核对。[新工作负载](../evaluation/test1-e2e/NEXT.md)先分析 BPO，再决定是否补齐三图。[测试进度](../evaluation/test1-e2e/ACCEPTANCE.md)区分同版三组、单组工程验证与历史调度。

## 当前选择

**新建 IDAX 批次默认** [standard-kvm-batched-report](dax-readahead/results/ACCEPTANCE.md#默认配置与回退)（`946901b455de050e98399fcf587c08146027c2a4ce3b2cdca3e46f7345d26930`）。`evaluation/run.sh init BATCH` 的 C 路用 1×4096、buffered RAM、guest expedited 和 indexed。共享读、封存尾页、原生自动预读和空闲小块报告开启，读后回收和清缓存关闭。报告沿用原 2 秒延迟。看 `page_reporting` 的 `checkpoint_small_pages` 和 `live_small_pages`，后者包含祖先工作。用 [C4 独立批 kVXvC4gp](../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)选定，本次 8.056 GiB、174.36 秒。相对历史 S、D 峰值分别低 19.43%、11.23%。这是同图跨批比较，[同版复测与跨任务覆盖](../evaluation/test1-e2e/ACCEPTANCE.md#下一步要补的证据)待完成。

**显式版本** [0.5 秒合并](../evaluation/test1-e2e/c4/batches/pHyXVrZU/ACCEPTANCE.md)用 `--standard-live-report`（`a8aef438`），峰值更低，时延略高于 D。只保留保存时报告用 `--standard-free-report`。旧通用入口可选 `--opt19-next`。显式安装参数和原对照保持固定。

### 先前对照

[C4 批次 40N9xYUg](../evaluation/test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md)显式使用 `codex-design-v1`，三图均冻结。系统端 `standard-kvm-clear`、buffered、guest expedited，S 保留缓存，D 打开 `--clear-cache`，I 用 `C --handoff indexed`。本组 I 为旧构建 `0ff3a448`，仅见[旧版同内核三组实测](../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/effects.csv)。PaTR 的 S 组首差触发停止，计时通过 3/9，未改变默认开关。原[自动试点 rqWPq8JD](../evaluation/test1-e2e/c4/batches/rqWPq8JD/ACCEPTANCE.md)只运行了上游 A。

[C4 工程批 ITKvs5XD](../evaluation/test1-e2e/c4/batches/ITKvs5XD/ACCEPTANCE.md)显式使用独立的 [copy_probe](../evaluation/checkpoint/rollout/copy_probe.py) 和 [copy_trace](../evaluation/checkpoint/probes/copy_trace.c)，沿用 standard-kvm-clear 和原 file_rq。仅工程批在 guest 中加载，相应回执排除出计时。该批仅定位原内核行为。

**显式实验** [standard-kvm-shared-reads](shared-reads/results/ACCEPTANCE.md)从 clear 单独派生，用 `--guest 1x4096 --standard-shared-reads buffered --guest-expedited` 和 `C --handoff indexed`。改动只在[实验内核](../idaxfs/linux/idax/standard-kvm/shared-reads.patch)生效，探针和非内核制品与 clear 一致。新内核单独核验[冻结 C4 BPO](../evaluation/test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md)，不启用清缓存。相对原 D，[单次峰值低 10.78%，墙钟增加 61.42%，内存时间积增加 54.86%](../evaluation/test1-e2e/c4/batches/SDVhpHJd/ANALYSIS.md)。暂不推广，主实验继续沿用 clear。

**显式实验** [DAX 预读与顺序读取](dax-readahead/results/ACCEPTANCE.md)从共享读取构建派生。两者都用 `--guest 1x4096`、`buffered --guest-expedited`、`C --handoff indexed`，保留清除关闭。见[构建与选择](../evaluation/setup/README.md#idax-的-dax-预读实验)。[预读版](../evaluation/test1-e2e/c4/batches/n8FhoSpj/ACCEPTANCE.md)用 `--standard-dax-readahead`，单次峰值比 D 高 2.59%，耗时高 2.47%。[增加顺序读回收](../evaluation/test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md)用 `--standard-dax-scan`，单次峰值比 D 低 19.86%，内存时间积低 12.59%，整图耗时相差 0.17%。后者保留作读后回收实验。重复私有扫描及频繁保存的代价待测，未切换主实验默认。

**待验证** [分散写入后的预读](dax-readahead/results/ANALYSIS.md)在 `dirty_gaps=N` 时会把两次写入之间的未改页一起放入普通缓存。`dax-readahead BATCH LABEL --gaps` 只选择诊断样例。位图策略和未确定来源的保守回退尚未作对照。

**显式对照** [Linux 自动预读](dax-readahead/results/ACCEPTANCE.md#linux-自动预读对照)用 `--guest 1x4096 --standard-native-ra buffered --guest-expedited`，未加读后回收。仅供机制隔离和[独立 C4 对照](../evaluation/test1-e2e/c4/batches/xYcqxhTg/ACCEPTANCE.md)，保留共享复制与显式预读保护，通用自动预读的未解析混合区间仍待核验。

**显式实验** [共享尾页与减少查询](dax-readahead/results/ACCEPTANCE.md#共享尾页与减少重复查询)用 `--standard-light-read`。[保存时报告空闲小块](dax-readahead/results/ACCEPTANCE.md#保存时报告空闲小块)用 `--standard-free-report`。两版都加 `--guest 1x4096`、`buffered --guest-expedited`、`C --handoff indexed`，保持自动预读，未加读后回收。前者[一次 C4](../evaluation/test1-e2e/c4/batches/gOuhHhid/ACCEPTANCE.md)为 171.90 秒、9.193 GiB。后者在原保存报告期间同时覆盖低阶空闲块，读回 `page_reporting.checkpoint_small_pages`。后者[一次 C4](../evaluation/test1-e2e/c4/batches/xAnwZB8T/ACCEPTANCE.md)为 169.23 秒、8.329 GiB，峰值比关闭普通预读版高 237 MiB，并发均值低 163 MiB。后续运行时报告对照以此为基准。

**新 rollout 从采样到回放统一为每台 1 vCPU、4 GiB。** 上游 `init "$B/upstream" --guest 1x4096`，工程与正式回放均采用[零模型等待](../evaluation/workloads/REPLAY.md#模型等待与单机规格)。旧 2 vCPU、8 GiB 采样批只读核账，重新采样需独立登记。

**开放式 rollout 使用统一的 [native-rollout-v2](../evaluation/workloads/SAMPLING.md#响应和动作怎样核验)。** 所有新登记和独立验证都使用 EPCC `deepseek-v4-flash`，开启思考并请求 `high`。每次接受一个原生 `shell_decision`，使用持久 Bash 防护。仅对未执行的格式错误自动复核。VM 内固定解析器选项，派发与反馈逐项核对。[反馈规则](../evaluation/workloads/REPLAY.md#反馈一致性)在登记时锁定，完整工具流按限定格式比较。截断流、交付物和终验严格匹配。旧批只按原协议离线复核。

**[单图工程批](../evaluation/workloads/SAMPLING.md#单图工程验证)** 显式登记 `--pilot c4-fork` 或 `--pilot maven-fork`。C4 在交付脚本首次出现时保存，Maven 在首次构建命令返回后保存。均恢复两路，新批采样和回放每台 1 vCPU、4 GiB，固定 `init BATCH --guest 1x4096 --standard-clear buffered --guest-expedited`，只做 [S 双次无模型回放](../evaluation/workloads/REPLAY.md#单图工程回放)。[C4 工程验收](current/results/ACCEPTANCE.md)使用 `rollout BATCH tool-diagnostics` 从原轨迹独立导出，恢复实测 shell 上限后每轮 24 份反馈精确匹配、4 份按工程规则匹配。上一版 Maven 需显式复算 `maven-diagnostics-v2` 才通过，保留原始差异。

**C4 显式登记 [`--pilot c4 --codex-design`](../evaluation/workloads/SAMPLING.md#c4-逐次决定与续采)。** `codex-design-v1` 先采自然主干，按完整工具边界记录 BPO 决定、PaTR 进展与唯一父代、TVCache 补采和四路来源。运行中用 `review` 和 `decide`。重建前缀逐条严格核对，`/app/shards` 的布局与版本观测独立于 P0 标签。离线核账和系统准入均验证来源。沿用上游 A 和 clear 构建，未增加内核开关。其余任务尚未接入人工调度。

**未指定该选项仍使用 [shared-rollout-v1](../evaluation/workloads/SAMPLING.md#新三图共用轨迹)。** 单题 `--pilot c4` 或 `--pilot maven` 核验 3/3，省略选项核验 24/24。BPO 建池，PaTR 核对父历史并补齐四路，TVCache 按四条完整提交构造[不对称树](../evaluation/workloads/TVCACHE.md)，仅按缺口补采。每张图要有四路并发波次。S、D、I 各冷启动回放一次，每题九次，不做页级诊断、后缀或复测。新批尚无实测收益。历史 `maven-frontier-v1` 只读复核。

正式对照的专用构建 `init BATCH --guest 1x4096 --standard-clear buffered --guest-expedited` 只供已通过整批核验的新图。S 默认 `native_cache.clear_cache=N`，D 显式使用 `S --clear-cache`，I 保持 `C --handoff indexed` 且清除关闭。仅 D 在每次实际保存的一致性确认后、RAM 导出前清理可回收的 guest 普通文件页。[构建与计数](../evaluation/setup/README.md#每次保存清除-guest-普通文件缓存) · [配对和复算](../evaluation/workloads/REPLAY.md)。历史 Maven 原图 3/3 冻结。额外的 `maven-module-tree-v5` 仅重建 TVCache，受控树在深度 1、2、3 分叉。BPO 和 PaTR 沿用同批原图。加上已记录的诊断字段核对后，9 组页诊断、18 组整图与 54 组独跑完成。六对整图的新增 RAM 镜像均减少，峰值下降 12.4% 至 17.9%。系统验证与原始失败分列在[三图验收](../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#maven-三策略与多深度前缀树)。

新增的 [Maven 文件页分析](../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md)只复算已有回执。BPO 三组同点确认跨父快照复用，D 的兄弟分支还会重建被清除的页。各次运行的物理页观测和无探针整图计时分开报告，构建与开关不变。

[Maven 早晚分叉](../evaluation/test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)是独立的单图对照。显式使用 [`prefix-deep`](../evaluation/workloads/SAMPLING.md#从准备到交付的八路分叉) 从 t4 派生八路，三组沿用上述清除版构建与开关。`tvcache-run` 只测这一张图。两轮中 I 的峰值相对 S 降低 25.82%–29.06%，相对 D 降低 10.62%–10.69%。保留最近待采进度的 [`--latest`](../evaluation/checkpoint/rollout/OBSERVATIONS.md) 仅用于附加诊断。后续 TVCache [结构检查](../evaluation/workloads/TVCACHE.md)同时要求早、晚分叉。

[GPT 批次](rollouts/controlled/gpt/results/ACCEPTANCE.md)与 [Flash 批次](rollouts/controlled/branching/results/ACCEPTANCE.md)均使用标准 KVM 的 `stream` 构建。图分别用 `--branch-gpt` 与 `--branch` 指定。短名仍指向 Flash。采样在上游 A 上进行，回放只读冻结输入。

| 使用场景 | 实际配置 | 范围 |
| --- | --- | --- |
| 正式 S 和 I | `init BATCH --guest 1x4096 --standard-stream buffered --guest-expedited` | 组上限 12 GiB、`--wait zero`、各组独立检查冷态，同一 VMM 和基底按需预读 |
| TrEnv-X 代理 S | `replay … S` | 只共享基底，保留增量封层和父 RAM 写时复制，关闭增量 DAX 和主动交接 |
| 按需增量映射 M | `replay … M` | [Maven 单图对照](rollouts/sharing/refill/results/ACCEPTANCE.md)沿用 stream，增量 DAX 开、保存交接关，和 S 都不主动归还父页。仅用于分离机制 |
| 实验 IDAX I | `replay … C --handoff indexed` | 增量映射、按写入索引交接和定向归还。核对 `handoff_mode=3`、`discard_handoff=Y` |
| 常规集成 C | [普通安装](../IDAX_sandbox/docs/runbook.md)，未选实验构建 | 仍依赖宿主扩展，常规交接和回退设置见下文 |
| 上游 AgentENV A | `build/fair/upstream` | 新 rollout 采样和前缀检查每台 1 vCPU、4 GiB。掉电恢复承诺未知 |

[C4 双方案交付](rollouts/sharing/delivery/results/ACCEPTANCE.md)用短名 `c4-delivery` 单独回放。沿用上表 stream 的 S 和实验 I，候选快照来自两路独立开发，保留各自版本。没有新增内核开关，原生 TrEnv-X 和单分支对照待验证。

**已验证的边界。** [逐组检查](rollouts/runtime/latency/results/ACCEPTANCE.md)保留两边相同的按需预读。`readaround` 的顺序提示与 `demand` 的替代策略只作历史对照。[旧版 readahead](rollouts/runtime/readiness/results/ACCEPTANCE.md)和 [stream 对照](rollouts/runtime/stream/results/ACCEPTANCE.md)各有独立分母。原生 Firecracker + XFS reflink、E2B、饱和部署及长期 GC 净收益待验证。历史 `--versions off` 仍会启用 Native GC。

### 标准 KVM 上的有效组合

核对 [构建清单与目标](../evaluation/workloads/runner/vm/target.py)、[运行策略](../evaluation/workloads/runner/vm/host_source.py)和 [guest 读回](../evaluation/workloads/runner/vm/damon.py)。安装目录均位于 `IDAX_sandbox/build/`。`wake` 是构建简称，旧文件图中的 W 与历史写回片段的 W 参数不同。

- **读与恢复**　`host_source=off`、`standard_prefault=ahead`、`restore_order=longest`。顺序窗口内合并单页解析，通过验证的连续段给出读取建议。每 VM 最多预填 128 KiB，RAM 快照下层 buffered，根盘继续 Direct I/O。详见[构建链](../evaluation/setup/README.md#同机读写与保存恢复)。
- **保存**　按候选稀疏读取页表、按字扫描，跳过已全部报告的空闲页链表。独占 RAM 临时文件可并行回读，失败走完整重算。启用 `IDAX_RAM_STREAM_HASH=on`，保留发布、同步及父退出核验。
- **交接与控制**　[冷父首次交接](standard-kvm/results/PARENT.md)对确认的基底最多提示 64 段、4 MiB。保留本地 HTTP、envd 和 guest 引导优化。服务端缓冲元数据读写，原生基底未命中时提交不可变层写回。guest 启动读回 `rcupdate.rcu_expedited=1` 和两个 normal 选项为零。见[恢复和冻结证据](standard-kvm/results/LIFECYCLE.md)。
- **历史层管理**　[五图回执复核](agent-rollout/results/ACCEPTANCE.md#五图机制复核)确认 `IDAX_COMPACT_MODE=auto` 和 `IDAX_COMPACT_SELECTIVE=on`，23 次保存均未触发压实。Native GC、旧绑定退役和冻结态清退沿用开启的默认值，未量出 Native GC 净释放量。独立的 `--versions` 实验不在这一组合内。
- **不在当前组合**　`cold`、`window`、`base`、`holes`、`placement` 和 `handoff-placement` 只留历史实现及回归，需要复查时另行构建。按需 guest 文件后备与原位提交已撤回。旧 `base` 和 `readahead` 安装均与正式 `stream` 安装分开。[GPT 计时](rollouts/controlled/gpt/PERFORMANCE.md)保留全部慢样本。

### 其他独立实验

| 入口 | 适用范围与边界 |
| --- | --- |
| [版本回收](standard-kvm/results/EVIDENCE.md#版本回收) | `version-reclamation/integrated` 的 `--versions off/discard/defer/reuse` 分别对照关释放、逐根释放、推迟和本批范围复用。Ruff 两轮少读约 46%，尚无稳定内存收益证明 |
| [文件生命周期](standard-kvm/results/EVIDENCE.md#文件生命周期) | `lifecycle`、`--trace-sources` 和 `--trace-layout` 只做诊断。标准路径保留 Native GC 与选择性压实 |
| [写回前检索与分叉后共享](standard-kvm/results/EVIDENCE.md#分叉与历史检索) | `--trace-content`、`--trace-writers`、`--trace-branches` 分批使用，不能把匹配量视为实际节省。`--late-binding` 为独立原型，未完成机制验收 |
| [历史文件与 pmem 对照](standard-kvm/results/EVIDENCE.md#文件与-pmem-对照) | 保留普通文件、pmem 与 OverlayFS 的机制核验记录。Shale 属于同期工作，不纳入本次论文对照 |

## 历史写回与交接配置

旧 opt19-next 的 W、T、B、TB 及后续实验开关按[片段证据](standard-kvm/results/EVIDENCE.md#保存与交接)和[索引与归还对照](standard-kvm/results/indexed-handoff/ACCEPTANCE.md)解释。各代的单字母缩写不可跨批复用。原开关表可用 `git show fc7d9fe3:improvements/STATUS.md` 查看。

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
