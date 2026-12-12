# AgentSandboxBench 与采样器统一改造计划

2026-12-12 · 本文保留原始设计与阶段验收条件。实施进展见[进度与待解决问题](progress_and_blockers.md)，本次交付的测量范围见[同宿主报告](same_host.md)。文中“现有”和“拟议”描述设计时的状态。

首个交付目标是**两套独立构建、三种运行模式、一份冻结轨迹**。用一条含多工具回复、原生快照和两个子分支的离线用例，跑通“上游环境写入 → ASB 直接读取 → 三种模式各自快照、恢复和回放”。先验证环境身份、每条命令、每次等待和每个分支，再扩大实验规模。

**交付要求。** 完成本计划并通过验收后，由 Codex 直接提交并推送到 `origin/sandbox`，再核对远端提交和全新克隆。交付版本移除整个根目录 `baselines/`、两个子模块指针及对应注册信息。保留已有 Git 历史和开发者本地工作。仅编辑本设计稿时不触发推送。

[三种模式与切换](#12-两套构建与三种运行模式) · [执行器和格式](#2-同一套执行器和轨迹格式) · [等待和分叉](#3-真实等待与完整交互轮次) · [Rollout 策略](#4-按真实策略产生轨迹) · [API 与任务](#5-api任务输入与质量控制) · [测量方法](#6-排除-harness-干扰区分测量范围) · [退化排查](#7-性能退化时如何定位) · [目录迁移](#8-目录精简和迁移顺序) · [实施清单](#9-实施阶段与退出条件) · [提交与推送](#10-codex-提交与推送)

## 1. 目标与边界

要回答的核心问题是，同一批真实 Agent 任务在相同工具操作、模型等待、分叉决策和资源限制下，IDAX 比标准 AgentENV 节省多少物理内存，付出多少快照、恢复、读写和尾延迟代价，最终能否在固定内存下完成更多有效工作。

| 阶段 | 唯一输入与执行环境 | 交付物 |
| --- | --- | --- |
| 真实采样 | 自研轻量级 Bash-only Agent Harness，默认 DeepSeek。只连接 A 组干净上游 AgentENV + Firecracker + OverlayBD，分支、断点和恢复只用原生 VM 快照 | 按任务、策略版本和批次冻结的事件序列，含真实命令、反馈证据、等待、父子关系和终态 |
| 参考复验 | 断开模型服务，用同一套命令执行器在全新 A 组实例上直接读事件并重做 | 每个事件的等价性、首个偏离点、任务得分和快照连续性报告 |
| 系统测量 | AgentSandboxBench（下称 ASB）离线读取**同一份、同一哈希**的事件，依次测 A 上游、B 集成栈 OverlayBD、C 完整 IDAX | 分后端的时间、资源、正确性与失败账本。各后端从同一逻辑初态独立执行并创建自己的原生快照 |
| 分析与发布 | 只读冻结输入和测量结果 | 配对统计、图表及无 API 密钥可复现实验包 |

采样、续采和参考复验只允许 A。B、C 仅参加冻结后的对比，不能影响模型看到的反馈和分叉选择。禁止 `docker commit`、容器执行兜底、把快照导成 OCI 再冷启动及跨模式传递快照。OCI 镜像仍可作为不可变任务输入。源码准备、构建、测试、采样、回放和出图均须能在**没有 `baselines/` 目录**的检出中完成，见[目录与迁移步骤](#8-目录精简和迁移顺序)。

沿用[评估指南](../../../docs/evaluation/02-evaluation-guide.md)的研究问题和[最新 workload 清单](../../../docs/evaluation/workloads.md)的选型。本文更新两者中有关轨迹格式、采样环境、分叉和等待的实施约定，并取代[旧整合计划](../../../evaluation/workloads/INTEGRATION_PLAN.md)中的 ASB 只读兼容方案及[采样器升级计划](../../../evaluation/workloads/SAMPLER_UPGRADE_PLAN.md)中的容器路线。

### 1.1 已核对的起点

以下为仓库 `9e5193ca` 及当前工作区的检查结果。这里的旧样本数量不代表已经完成同策略在线采样。

| 位置 | 当前行为 | 改造要求 |
| --- | --- | --- |
| [workloads](../../../evaluation/workloads/README.md) 和 [ASB 注册表](../../../evaluation/AgentSandboxBench/scripts/workload_registry.py) | 18 项、199 条 `public_multi`、21 条 `legacy_exp3`、0 条 `live_llm`。ASB 另有 14 项配置，14 份与任务下的 `compat/asb.json` 字节相同 | 单一任务定义，公共库、历史、真实采样、测试夹具分开。补齐真实题面、最终 OCI manifest digest 和可执行验收器 |
| [Sampler](../../../evaluation/workloads/tools/live_sample_rollouts.py) 和 原容器驱动 `container_driver.py` | 绑定 DeepSeek 和 Docker，逐次重建 shell，在命令之间可截断一轮。磁盘检查点无法保证进程连续性 | 共用 AgentENV 运行时、持久 Bash 和整轮提交逻辑 |
| [采样记录](../../../evaluation/workloads/tools/live_records.py) 和 [ASB 引擎](../../../evaluation/AgentSandboxBench/scripts/rollout_engine.py) | 采样把一轮等待放到首条命令的附表，回放在每条命令后等待。无工具的末轮容易丢失 | 一轮一个模型等待，随后执行零至多条工具调用 |
| [拓扑生成](../../../evaluation/workloads/tools/live_topologies.py) 和 [矩阵入口](../../../evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py) | 非独立节点可混入独立组，公共前缀可被重标为 BPO。旧路径可循环复用后缀、按 250 ms 排队，默认等待 4 s | 按已发生的策略决策回放。正式入口拒绝补齐路径、补造分数和缺失等待 |
| [ASB 运行时](../../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py) | 已有原生快照操作，但默认二进制来自 `idax_root`，逐命令启动 Python 和 Bash，写结果文件并同步落盘 | 抽出共用运行时，显式核实上游构建身份，移出逐步探测和同步写盘 |

当前 `baselines/AgentENV` 的 `29360d3` 已包含本地提交，工作树还有 OverlayBD 改动。[准备脚本](../../scripts/prepare.py#L15-L30)会复制工作树差异，现有 `vendor/agentenv` 仍通过 Git `alternates` 借用子模块对象。仅移动目录或关闭 IDAX 都无法获得干净上游。旧结果保留原提交、构建和配置证据，不能追认成 A 组数据。

### 1.2 两套构建与三种运行模式

| 标识与统一参数 `backend` | 构建 `build_flavor` | 根文件系统和配置 | 实验角色 |
| --- | --- | --- | --- |
| A · `agentenv-upstream` | `upstream` | 未打 IDAX 补丁的 AgentENV、配套 Firecracker、guest 内核与 tools，原生 OverlayBD。只写上游支持的配置项 | 唯一采样与参考环境，论文的上游基线 |
| B · `overlaybd-preserve` | `integrated` | `firecracker.storage_mode="overlaybd"`，保留集成栈的 OverlayBD 路径，不启动 IDAX 原生存储运行时 | 量化公共改动和配置的合计影响，提供同栈对照 |
| C · `idax-full` | `integrated` | `firecracker.storage_mode="idax"`，使用与 B 相同的构建产物，启用 Rust broker、增量 seal、合并启动、选择性压实、handoff 和 RAM ZERO 优化 | 完整被测系统 |

**现有 `--mode` 只选择集成栈的存储路径。** [configure.py](../../scripts/configure.py) 的 `overlaybd` 和 `idax` 分别对应 B 和 C 的根盘路径。选 `idax` 后还要核对完整优化参数，才能标为 `idax-full`。[运行时选择逻辑](../../src/agentenv/idax.rs#L32-L71)在 OverlayBD 模式跳过 IDAX，但 B 仍可能受公共 I/O、索引更新、ublk FLUSH、VMM、内核和 guest helper 的影响。关闭 `body_direct_io` 也不能还原 A。影响方向和幅度需实测。

**拟议接口，尚未实现。** 构建时按 `--flavor` 选择产物，运行时只选 `--backend`。矩阵沿用 `--backends`，新增 `--campaign` 直接读取冻结清单，任务、策略和真实等待由清单确定。切换模式须清理本轮自有服务，再用目标清单启动新实例。运行中的 VM 不热切换。下例从仓库根目录执行，最后一条沿用未传 `--execute` 时只列出实验组合的行为。

```bash
bash IDAX_sandbox/scripts/build.sh --flavor all
python3 IDAX_sandbox/scripts/configure.py --backend agentenv-upstream
python3 IDAX_sandbox/scripts/configure.py --backend overlaybd-preserve
python3 IDAX_sandbox/scripts/configure.py --backend idax-full
python3 evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py \
  --backends agentenv-upstream,overlaybd-preserve,idax-full \
  --campaign evaluation/workloads/campaigns/offline-smoke/campaign.json \
  --output evaluation/.artifacts/offline-smoke
```

将 [backend_profiles.py](../../../evaluation/AgentSandboxBench/scripts/backend_profiles.py) 的模式定义集中到 `evaluation/rollout/`，由配置生成、采样器和 ASB 共用。一个名称唯一解析到构建清单、配置模板、允许的环境变量和启动后核验规则。采样器默认 A，显式指定其他模式时在读取密钥和发请求之前拒绝。旧 `--mode` 只在开发入口暂时映射到 B/C，与 `--backend` 互斥。`overlaybd-damon`、`overlaybd-ksm`、`idax-static-base` 和 `idax-no-*` 等保留为独立消融，默认主矩阵只列 A/B/C。

### 1.3 如何确认实际运行的环境

1. **构建时锁定来源。** 从 `config/sources.lock.json` 生成每套 `build-manifest.json`，记录源码提交、补丁顺序和摘要、构建参数、工具链、依赖锁与最终二进制、内核、tools 镜像的 SHA-256。用规范化清单的摘要作 `build_id`。A 的项目补丁列表必须为空。B 和 C 共用一个 `build_id`。
2. **启动前按模式生成配置。** A 使用上游模板和允许列表，不写 `storage_mode`、`idax_*`、`body_direct_io` 等扩展键，不继承 `IDAX_*`，不注入 `idax-guest`。B/C 关闭 KSM 和 DAMON，保持相同资源、内存快照、气球设备、缓存与 GC 策略，要求正文直接 I/O 和持久化 FLUSH。仅 C 注入完整 IDAX 参数。配置缺失、版本不支持必需选项或哈希不匹配时终止，禁止从另一构建补文件。
3. **启动后回读证据。** 核对 `server`、`aenv`、`uvm-ublk-daemon`、Firecracker 的实际可执行文件与参数、tools 中的 `envd`、guest 内核、宿主内核和 KVM 能力。核对根盘设备、backing 和 broker 运行状态。C 的 RAM 快照仍可走 OverlayBD，单凭发现 ublk 进程无法区分 B/C。将请求值、实测值和证据来源分别记为 `requested`、`effective`、`evidence`，不能确认时写 `unknown`。身份不符直接判该次失败。
4. **区分配置与运行实例。** 对模式、构建和实验参数计算稳定配置摘要，端口、临时路径和 `run_id` 单独记入本次实际配置。每次回放保存 `backend`、`build_id`、两份配置摘要、宿主身份和事件哈希。重试与续跑须重新校验稳定输入。进程哈希、设备核验和持久性测试放在计时外或独立的同构校验轮，保留证据引用。

## 2. 同一套执行器和轨迹格式

### 2.1 保留轻量 Bash-only Harness

只暴露 `bash(command)`。模型负责选动作，Harness 负责请求、校验、顺序执行、反馈、超时、预算和结束。任务知识、安装步骤和判分规则留在任务定义中。禁止按任务改写命令、插入子目标、替模型修复失败或预先注入测试答案。

从 ASB 的 `CommandBackend` 提取两端共用的 Python 包，统一 `start / exec / snapshot / fork / retire / release`、事件写读和 Shell 语义。采样与回放共用一套状态机，只有“下一轮来自 API 还是冻结事件”和“服务实例”不同。ASB 保留实验编排、监控和统计，不再维护另一套命令表示。无需引入第三方 Agent 框架。

- 保留现有 Prompt 承诺的跨调用工作目录和变量。建议在 guest 内用一个非交互持久 Bash，借助独立控制通道和有界输出管道执行命令。宿主通过 AgentENV 重连，不依赖分叉前的宿主连接。控制消息与 stdout/stderr 分流，防止命令输出被误当控制帧。固定 uid、初始 cwd、环境、umask、locale、shell 选项和超时语义。
- 原样保留命令字节，包括引号、空白、换行与 here-doc。按回复中工具调用的出现顺序执行，按调用 ID 配对结果，同一回复中的多条命令共享同一 Shell。流式排空输出，分别记录原始 stdout/stderr 长度、摘要、退出码、信号、截断方式和模型实际看到的字节摘要。初始沿用 4096 字节首尾截断。普通非零退出如实反馈。
- 超时后取消目标前台进程组并确认收尾。显式后台任务须有独立输出和生命周期，保留合法常驻服务。Shell 退出、连接断开或状态不明时记录独立终止原因，禁止静默开新 Shell 续跑。脚本内的 `sleep` 属于任务行为，照常执行。
- 按 A 组锁定版本的原生快照语义，父 VM 创建快照后可以继续运行。用 `aenv` 或等价 API 完成 `start --cold -d`、`snapshot create <sid>`、`start -d <snapshot-id>`、`rm <sid>` 和 `template delete <snapshot-id>`。分开计时快照提交、恢复请求、控制通道重连与可执行就绪。快照由创建者管理，最后一个恢复和依赖者释放后才回收。
- 验收时让父 VM 设置变量、激活虚拟环境、打开文件、保持 mmap 和本地服务。恢复两个孩子后验证工作目录、变量、文件偏移、匿名内存、服务计数器连续，并验证各自写入互不可见。单独测试父继续、父退出、孙代恢复和异常取消。外部网络连接不假定可继承。

### 2.2 一份可直接执行的事件记录

建议命名为 `trace_version=2`。每批目录仅需 `campaign.json` 和 `events.jsonl`，超大流可按事件边界分片并在清单锁定顺序和 SHA256。正文较大的命令和必要输入可按内容哈希引用。**采样器直接写 v2，ASB 直接读 v2。** 两者引入同一份类型、JSON Schema、读写器、引用解析、状态机和校验函数。禁止新增 `export_live_replay.py`、中间计划或第二套回放 DSL。

| 文件或字段 | 约定 |
| --- | --- |
| `campaign.json` | 采样环境 A 的源码锁摘要、`build_id` 和生效配置摘要，任务版本、来源切分、批次和组 ID、内容锁、镜像及资源、Harness 与策略指纹、模型请求配置、调度与预算、验证规则、时钟、事件文件哈希及封存状态。固定清单后只读 |
| 事件头 | `event_id, seq, group_id, branch_id, turn_id, kind, after[], start_ns, end_ns, payload`。时间为同一宿主单调时钟相对本批起点的整数纳秒。非轮次事件允许 `turn_id=null`。并行事件可重叠，`seq` 仅用于稳定读取和并列裁决 |
| 分支和快照 | `parent_branch_id, parent_turn_id, checkpoint_id, history_sha256, owner_branch_id`。使用逻辑快照 ID，各后端在本轮映射到真实句柄。子分支只记新增事件，共享祖先的调用、等待、费用和快照只记一次 |
| 证据和测量结果 | 采样侧含原始观测及摘要。回放侧将 §1.3 的环境证据绑定到 `run_id`，按 `run_id + event_id` 另存实测、比较结果与偏离原因。运行时额外执行的缓存恢复操作带来源 ID。结果文件不能反向改写事件 |
| 私有材料 | 提供商会话状态、完整响应、原始输出、重试日志和快照句柄隔离存放。可发布记录只含必要命令、脱敏证据与时间，不含密钥、私有推理内容或宿主凭据。离线回放不依赖私有会话 |

每个分支按因果顺序消费事件，跨分支只等 `after[]` 声明的依赖。拓扑、命令列表、时间表、Trie 和成本都是可重建的查询结果。正式回放不读旧的 `actions.tsv`、`rollouts.json`、`live_timing` 或单独拓扑文件。历史数据继续按原版本归档，缺少轮次或时间的输入不得宣称具备真实等待。

| 事件 | 必要内容 | 离线语义 |
| --- | --- | --- |
| `ARRIVE / START` | 外部到达偏移、资源请求、启动方式、实际就绪与排队 | 按给定负载到达，在本后端申请资源，实测启动 |
| `MODEL_WAIT` | 请求 ID、各次尝试时间、实际等待、完成原因、usage、回复摘要、有序调用 ID 列表，可为空 | 在本轮工具之前注入一次等待，不请求模型 |
| `TOOL` | 调用 ID、原始命令、执行约定、反馈摘要、退出状态、采样实耗 | 在目标 VM 真执行并校验。采样工具耗时只作参考 |
| `TURN_END` | 已返回的调用列表、上下文摘要、剩余预算、可否续采 | 提交整轮，检查是否可以建立分叉点 |
| `SNAPSHOT / FORK` | 逻辑快照、父轮、触发规则、所需历史哈希和子分支 | 本地重新快照和恢复，显式记录父 VM 去留 |
| `SELECT / SCORE / PRUNE` | 候选、分数来源、选中边、预算变化、释放对象 | 按已记录的决策重演搜索，不向后端重新询问模型 |
| `TERMINAL / VERIFY / RETIRE / RELEASE` | 终止原因、验收范围、预期得分、VM 和快照的依赖 | 任务结束、判分、销毁 VM、删除快照分别计时。可在独立复验轮判分 |

快照记录 `purpose=rollout|recovery|diagnostic`。策略必需的快照及搜索候选全部重做并计费。仅用于防中断或检查产物的快照保留在采集审计记录中，不能混入主性能轮。任何一次实际分叉依赖的快照都必须列为 `rollout`。独立复验时检查去除诊断动作后任务行为是否一致。

控制器在请求、工具执行和快照前记录意图，成功后提交结果。中断只从上下文与原生快照同时确认的完整轮恢复。未确认执行结果的写操作或可能已计费的请求标记 `indeterminate`，保留证据，禁止盲目重试。跨重启使用新的时钟段，运维中断时长不算模型等待。分片缺失、哈希不匹配、依赖环、重复消费、未封存或预算越界都拒绝进入正式回放。

## 3. 真实等待与完整交互轮次

### 3.1 分叉的唯一合法边界

一轮从提交一次模型请求开始，直到收到完整回复、依序执行其全部工具、把每条观察按调用 ID 写回上下文并提交 `TURN_END`。以下条件必须同时满足。

1. 该轮有有效后续决策，尚未终止、剪枝或用尽预算。没有在途请求、半截 JSON、未执行命令、未回传结果或悬而未决的前台命令。
2. 模型上下文与 VM 状态对应到同一个 `TURN_END`。对选定或须保留的候选边界，先记录父轮、历史哈希和不可变原生快照，再允许主干发起下一轮。若分叉决策稍后才产生，只能使用当时已捕获的状态。
3. 子分支继承相同题面、系统提示、工具协议、历史反馈、Shell 和剩余上下文预算。恢复后第一步必须独立发起下一轮模型请求。禁止继承父分支已经生成但尚未执行的工具。命令数阈值只用于预算，不充当分叉位置。
4. 轮内遇到 setup 条件先记候选，整轮结束再核验。若这一轮已经开始消费产物或写出私有结果，不能倒切到两条命令之间。无合格切点就记录未覆盖。独立冷启动和预备空根无需伪造第 0 轮。

下面是离线测试夹具，只有控制流含义，禁止混入论文轨迹。

```text
r0   ARRIVE → START → MODEL_WAIT(3 s, calls=[A,B]) → TOOL(A) → TOOL(B) → TURN_END(1)
                                                                         ↓
                                                         SNAPSHOT(s1) → RETIRE(r0)
r1   FORK(s1) → MODEL_WAIT(2 s, calls=[C]) → TOOL(C) → TURN_END(2)
              → MODEL_WAIT(7 s, calls=[]) → TURN_END(3, terminal) → TERMINAL → RETIRE
r2   FORK(s1) → MODEL_WAIT(5 s, calls=[]) → TURN_END(2, terminal) → TERMINAL → RETIRE
     RELEASE(s1) 依赖所有使用者解除引用
```

断言 `A` 与 `B` 之间没有额外等待或分叉。父前缀只执行一次，两个孩子均从下一轮生成。等待合计为 17 s，理想并行下等待主导的关键路径为 12 s，均不含真实工具及生命周期成本。无工具的结束轮仍纳入费用与持有 VM 的时间。

### 3.2 记录和回放的时钟

[当前 HTTP 客户端](../../../evaluation/workloads/tools/deepseek_client.py)的 `api_latency_ms` 主要覆盖成功的单次请求，无法代表沙箱等下一条决策的总时长。对每轮在控制器同一时钟记录以下边界。

- `ready_ns` 为上轮结束且本次模型决策可提交的时刻。另记获取 API 槽位、每次请求发出、首次可见增量、响应结束、退避开始与结束、完整回复可供执行的 `decision_ns`。非流式首 token 时间填 `null`。guest 时钟只算本地持续时间，不与宿主绝对时间相减。
- `observed_wait_ns = decision_ns - ready_ns`。分解为客户端限流排队、各次请求往返、重试退避和本地处理残差，按不重叠区间对账。它表示客户端可见的模型等待，包含网络和服务排队，无法从中还原模型内部纯推理时间。另记工具反馈就绪到请求可提交的控制器间隙，避免将日志、探针或快照归入模型耗时。
- 第一轮、最后一轮、零工具终止、失败尝试和限流均保留。队列中尚未分配 VM 的时间只算排队。以 `START/FORK` 到 `RETIRE` 的实际区间确定 VM 驻留，快照另计至释放。采集时 API 信号量造成的等待单独报告。

| 回放设置（拟新增） | 等待处理 | 回答的问题 |
| --- | --- | --- |
| `recorded`，主实验 | 逐轮原样注入 `observed_wait_ns`，已记录的 API 排队与重试只注入一次 | 在这批实际服务节奏下，VM 场景的内存时间积分、端到端吞吐与并发是多少 |
| `zero` | 模型等待置零，保留到达、命令、快照、恢复和依赖 | 移除外部等待后，存储和 VM 操作占多大比重 |
| `request-only` | 只保留各次 API 请求往返，排除本地排队、退避和处理残差 | 客户端限流和 Harness 本身对驻留时间的影响有多大 |
| `scaled(α)` | 同一事件按比例缩放等待，建议 0.5、1、2 | 等待长短与回收策略如何改变结论 |
| `fixed(4s)` | 仅用于重现旧控制条件，每轮一次，明确与旧版每命令等待的差异 | 新旧行为差异有多少来自等待口径 |

外部到达按相对起点调度，后继决策从实际依赖完成后开始等待，分支间允许并发。自反馈生产模式按组完成再放行下一组，另用固定到达流测过载，两者分开标注。禁止按录制的绝对结束时间追赶或补睡工具、启动、快照延迟。仅对模型等待设置单调时钟截止时间，记录请求值、实际值、唤醒误差和调度积压。并发时分项求和表示累计工作量，整组历时用首个到达至最后一个终态独立计算，另报清理完成时间。

缺等待字段时 `recorded` 直接失败。真实 0 和未知值必须可区分。保留所有等待版本对应的同一原始哈希。零等待或缩放导致后台服务未就绪等分歧时计入该档失败率，不能额外加 sleep 修复。

## 4. 按真实策略产生轨迹

### 4.1 公共采样协议

一个 `campaign` 锁定任务和策略配置，可含多个独立 `group`。一组对应同一题面、初态和策略的一次采样预算。以真实模型反馈驱动下一轮，先冻结轨迹再比较系统。此处研究 RL 的 rollout 与环境执行阶段，API 没有参数更新或训练器，结论限于固定策略下的系统代价。

- 固定厂商、模型名和实际返回版本或指纹、请求参数、Prompt、工具 schema、上下文裁剪、镜像、资源、超时与奖励版本。指纹不可得记为未知，服务漂移另开批次。不同模型、混合温度、公开库和历史样本不能混组。随机种子只保证本地调度可复查。
- 分开配置 `group_size`、`max_live_vms`、`max_inflight_requests`、`max_active_groups` 和快照预算。现有 K=8、并发上限 4 不能表述成 8 路同时运行。记录实际峰值、时间加权并发、到达、阻塞和释放。分支按就绪执行，除算法有要求外，短分支无需等待最慢兄弟才销毁。
- 固定总轮数、工具次数、上下文、生成 token、墙钟和费用上限。保留原配置的 40 次工具调用、4096 输出字节、180 s 工具超时作为首轮候选，先核验是否截断构建类任务。轮内预算耗尽则标为截断，保留已执行部分，禁止在此处分叉。
- 保留真实重复样本、失败尝试、零步结束和全组同奖。分别报告请求数、实际终止数、成功数、有效失败、独立路径数、剪枝数、故障和消耗。前缀节点不充当独立样本，禁止循环复制、改写命令和只挑成功轨迹。

### 4.2 策略与原论文的对应

**独立组和条件续采。** 参考 [DeepSeekMath §4.1](https://arxiv.org/pdf/2402.03300) 的同题同策略成组采样。首批建议每组 8 条，先验证 4 路资源上限，再在资源允许时放开到实际 8 路。

| 模式 | 如何采样和回放 | 统计边界 |
| --- | --- | --- |
| `cold-grpo` | 同题面独立启动 G 个标准 VM，每个从第一轮自行生成。分支独立结束，组收齐后再做组内奖励统计 | 报奖励分布、零方差组、有效完成率及组内重复率。若计算标准化相对奖励，零方差组单列。称 GRPO 式采样 |
| `setup-prefix` | 模型自然完成准备工作后，在首个符合预登记条件的完整轮次创建快照。停止父 VM，恢复 G 个孩子各自续采 | 父节点只算一次准备成本，G 条为条件样本。分别报告含 setup 与只算后缀的结果。它是共享状态上的工程变体，不并入冷启动组 |
| `cluster-mix` | 组合已冻结的真实组，保留组内因果关系。显式给出组间到达来源、任务比例和调度上限 | 属于负载调度实验。人工设定的到达率单列，不宣称来自训练集群 |

**BPO 分支。** 依照 [Branching Policy Optimization §4.1–4.3](https://arxiv.org/html/2607.14171v1) 区分主干与兄弟。主干持续到终态，选 M 个完整交互边界，每处宽度 K **包含原主干续跑**，只新增 K−1 条从该状态重新请求模型的兄弟。总回报样本为 `1 + M × (K−1)`，例如 M=2、K=4 对应 7 条，配对比较用 G=7。另报总 token、工具和快照成本。分支局部可计算各自回报减其他兄弟平均回报，保留零差异组。

- 原论文按下一决策首 token 分布的熵选主干 Top-M，带最小间距。全局排序依赖主干完成。若实现该路线，先在合法边界保留候选快照，主干结束再选择和释放，完整重演候选捕获、保存和拒绝成本。不可事后凭步号恢复不存在的状态，不能使用未来任务得分挑点。
- [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) 的 top-logprobs 有数量上限，不能假设能得到工具决策所需的完整分布。首版采用预登记、带种子的合格轮次抽样，标为 `branch-uniform`。需要全局均匀选 M 点时可用蓄水池抽样，记录替换及释放操作。若后续可观测截断分布，单列 `branch-entropy-proxy`。只有获得相应概率证据才报告熵调度结果。缺合法切点时保留实际规模。
- 原 `bpo_continue_k8` 默认的 `hotpath_ready` 归入 setup。禁止把独立轨迹的事后公共前缀树、手选早晚步号或工具耗时当作 BPO 决策。

**在线 TVCache。** [论文 §3](https://arxiv.org/pdf/2602.10986) 和[项目](https://github.com/TVCache/TVCache)研究工具历史对应的状态复用。它是独立 rollout 的执行优化。用同一组 `cold-grpo` 事件分别运行缓存关闭和开启。ASB 按真实到达在线构建 Tool Call Graph，只能使用已发生的历史。命中判定不可读取未来前缀或预期输出。缓存模式把独立组的 `START` 视作逻辑会话开始，按需分配物理 VM，记录实际申请、复用和释放事件，分别统计逻辑并发与物理驻留。

1. 按任务、基础镜像、输入和执行约定隔离缓存。键包含从根开始的完整工具历史、命令原始字节、轮次边界和必要的状态身份。相同末命令不足以命中。缓存保存实际观察结果，命中后仍核对该分支预期反馈。时钟、随机性、后台变化或外部状态不能保证等价时，禁用相应路径复用。
2. 满命中返回缓存输出，部分命中从最近可恢复祖先派生，真实重做缺失动作，禁止重复计入模型等待。并发相同请求可合并，单列等待命中与现成命中。**工具输出可逐调用缓存，VM 只在完整轮末快照或派生。** 轮内部分命中需要实际状态时，从上个可用轮末恢复并重做必要命令。公布这一粒度与论文的差异。
3. 借鉴选择性快照，比较已执行工具的重做成本与捕获加恢复成本。同步提交后可后台预派生，未就绪则按需恢复。按任务限制存活 VM、快照字节与缓存输出，引用计数保护恢复中的对象，优先淘汰预期复用较低的子树。将现有 LRU 和每步快照留作消融，报告未使用的预派生成本。
4. 主对比固定相同的准入参数、资源上限和到达流，记录实际命中、补执行、淘汰及驻留，允许因后端速度产生不同决策。另做冻结缓存决策的配对控制，在同一逻辑操作序列下拆分存储开销。缓存策略实验中的根预热、预派生、缓存驻留与回收全部计费。跨组只允许在明确的预热实验中复用。

**Beam 与 MCTS 分开。** 先实现有真实反馈的 `beam-search`，每个候选按整轮独立生成，用固定可执行的阶段评分器保留 Top-B 并立即释放剪枝节点，原始得分、候选命令、并列规则和资源使用均保留。初始可用深度 3、宽度 2、扇出 2。无可靠阶段评分时只报告真实续采树。

后续 `mcts` 参考 [SWE-Search](https://arxiv.org/pdf/2410.20285) 的选择与价值评估，提供 UCT 选择、独立扩展、评估或模拟、访问次数与价值回传、预算停止和祖先重访。记录每次选择前的统计量、评分来源和路径，离线重放逐节点决策。自研 Bash-only 版本须说明与原多 Agent 方法的差异。旧 `beam_mcts` 的随机回溯、静态分数或每代同一命令序列均不能作为 MCTS 证据。

## 5. API、任务输入与质量控制

### 5.1 DeepSeek 先行，可配置 OpenAI

保留 [DeepSeek 客户端](../../../evaluation/workloads/tools/deepseek_client.py) 与[已有默认配置](../../../evaluation/workloads/tools/live_config.py)。把厂商差异限制在请求发送、会话延续、参数校验、usage 和费用解析中。共用接口接收历史、Bash schema 和预算，返回有序工具调用、结束原因、usage、请求时间线和下轮所需的私有会话状态。两家使用相同的事件写入逻辑。

| 配置 | 约定 |
| --- | --- |
| 默认 `provider=deepseek` | 以 `deepseek-flash`、thinking 开启、`reasoning_effort=low` 起步。按[官方工具交互要求](https://api-docs.deepseek.com/guides/thinking_mode/)保留续轮所需的 `reasoning_content`，仅在受保护的会话内传递。Thinking 开启时不使用无效的 temperature 调度 |
| 可选 `provider=openai` | 预留独立 endpoint、model、reasoning、key 环境变量名和费用表。采用 [Responses API 无状态会话](https://developers.openai.com/api/docs/guides/reasoning)，`store=false`，按顺序保留所需返回项、加密状态和工具结果。独立批次、默认关闭 |
| 两者共用 | 上下文超限、无效参数、调用 ID 不配对或供应商版本不符时明确报错。记录实际生效配置、请求标识、缓存命中与未命中 token、输出和推理 token 口径、尝试次数及费用表版本，避免重复计费。未知费用单列 |

默认离线。单测、预检和回放不得读取真实密钥或触发模型请求，环境里已有密钥也不自动启用。在线阶段仅宿主采样进程读取对应密钥，按厂商限制目标地址，禁止跨厂商回退。guest、日志、快照与 Git 不得含密钥。请求发出前并发预留 token 和费用预算，超限停止接纳新请求。仅按已登记的可重试错误退避，模型调用重试不得重复执行已提交的工具。

### 5.2 补齐任务契约和真实验收器

[现有输入解析](../../../evaluation/workloads/tools/live_config.py)可识别的直接 verifier 命令在 18 项中为 0。旧 `validator.rules.kind` 可用于迁移现有断言，不能自动证明新轨迹通过。每项固定官方题面来源与哈希、源码提交、架构、最终镜像 digest、依赖资产锁、资源、网络策略、初始化、验证器版本和奖励映射。当前 12 项锁 manifest、2 项锁 config、4 项仅有构建描述，后两类需要补齐可执行镜像身份。

- 外部依赖通过固定版本的本地只读源提供。真实安装、解压、下载写入和后续加载仍由 Agent 在 VM 中完成。采样和回放使用同一布局，不可把待测增量提前烘入基础镜像。禁止将验收答案暴露给 Agent。
- setup 证据须含初态、完成轮、产物身份与完整性、快照引用、孩子恢复状态和后续实际访问。用任务自带信号或轻量元数据识别候选，在独立复验中核对哈希、加载和访问证据。预装目录非空、临时文件非空或部分下载均不达标。未重读的孩子仍计入原组，单列覆盖率。
- 将 `terminal_reason`、`replay_equivalent`、`task_reward` 和 `infra_status` 分列。正常结束、模型截断、步数耗尽、超时、策略剪枝、供应商故障、VM 故障、结果偏离独立编码。模型失败可以被准确重放，不能以命令成功率、工作树是否变脏或模型声称完成来代替奖励。
- 采样给每条可判分终态执行真实验收。回放逐命令核对退出码、信号、输出和模型可见反馈，终态核对任务产物与得分。只允许采样前声明的易变字段规则，保留原始摘要，报告严格一致和语义等价两档。首次关键差异立即停止该路径，标记受影响后代，保留故障证据与原分母。
- 正式性能轮只做轻量在线核对，重型验证在等输入的配对复验轮中完成，标明验证覆盖。若评分决定后续搜索或 RL 同步屏障，另测含真实评分的完整周期，报告评分耗时和 VM 占用。未验证的样本不能计为通过。

### 5.3 首批工作负载

沿用[工作负载筛选结果](../../../docs/evaluation/workloads.md)。先用 Xarray 验证历史连续性，拿到 API 后优先采 HF 和 C4，覆盖运行期共享和私有写入两个方向。表中为待验证的采样机会，未发生相应行为时如实报告。

| 任务 | 首选运行方式 | 必须核对的证据 |
| --- | --- | --- |
| `pydata__xarray-6992` | 独立组、主干分支 | pytest 与补丁一致，既有 `/testbed` 不能触发 setup |
| `prettier__prettier-6604` | 独立组、TVCache | 补齐原题与固定版本，核对 Jest 和补丁。允许零自然命中 |
| `mozilla__pdf.js-20957` | 独立组、setup 续采 | 补齐依赖路径和 manifest，确认真实安装、分支重读和 CLI 测试结果 |
| `hf-model-inference` | 独立组、setup 续采 | 对齐官方 `/app/model_cache/sentiment_model` 与旧 `/opt/asb-work/model` 差异，锁权重哈希，验证实际映射、推理和服务响应。服务已启动后的快照另测进程连续性 |
| `count-dataset-tokens` | 独立组、有证据再续采 | 锁样本行数与分词器，独立复算答案。核对上游输入与历史缩小样本差异 |
| `SQLite_494` | 事务前的整轮分支 | 先在统一注册表接入，锁数据库与日志模式。验证目标行、未变行、完整性和父子隔离 |
| `reshard-c4-data` | 独立组、TVCache、写出前合法分支 | 保留高私有写负载，检查分片约束与完整恢复后的目录和内容哈希 |
| `large-scale-text-editing` | 独立组、编辑前合法分支 | 保留共享迅速消失的负例，核对 Vim 操作约束与最终 CSV 字节 |

## 6. 排除 Harness 干扰，区分测量范围

### 6.1 三种实验轮次

| 轮次 | 启用内容 | 可以报告的结论 |
| --- | --- | --- |
| 主性能轮 | 改造后的 `light`，宿主低频连续采集，完成即回收。相同持久 Shell、观测截断和命令执行路径 | 组历时、吞吐、工具和 fork 分位数、cgroup 峰值与积分、CPU 和 I/O。无 PFN 暂停、强制终态驻留或全量校验 |
| 物理内存与正确性复验 | `calibrated / audit`，在标记的同一逻辑阶段核对 PFN、共享、恢复、任务结果和隔离 | 去重物理页及组成。若保留所有 VM 做终态对齐，注明存活数量与屏障。禁止把这轮的积分、延迟或密度混入主性能图 |
| 测量开销对照 | 相同后端与输入分别关闭可选观测、开启轻量观测、开启完整审计，另测空命令和小输出/大输出 | 量化 Harness、控制通道、采样器和验证开销，检查是否改变后端差异 |

1. **隔离宿主资源。** 镜像准备、控制器与日志、被测服务分属独立 cgroup，控制器和监控尽量绑定到预留 CPU，记录 NUMA、频率、内存墙、swap、宿主压力和后台 I/O。计入被测 VM、VMM、AgentENV 服务、ublk、IDAX broker、快照、预派生与必要后台 GC 的开销。跨组共享页同时报告宿主去重口径。单列控制器与整机总量，不能把必要服务移出统计。
2. **去掉高频干扰。** 移除 Harness 自动执行的逐步 `git status`、递归 `find`、反复启动解释器、整树哈希、每步 `fsync` 和无条件快照。模型亲自发出的同名命令仍照原样执行。回放前加载并校验事件，控制器内存缓冲测量结果，异步批量写独立目录。显式报告缓冲区溢出、丢事件和落盘失败。
3. **分别计时。** 在 guest 内记录命令开始至前台完成，在宿主记录调度、执行 RPC、结果可用、反馈处理、等待、快照提交、子 VM 就绪和清理。持续服务和后台子进程用 VM/宿主计数补足。命令时间不含 Harness 探测与日志。端到端结果保留真实必需开销，不用空命令均值逐项扣除。驻留 Bash 及必要通信仍有成本，用对照实验量化。
4. **继承已有修复。** 复用 [prepared_image_cache.py](../../../evaluation/AgentSandboxBench/scripts/prepared_image_cache.py) 的隔离流程，核实标准上游可复用的部分。冷态按“独立转换 → 关闭准备服务 → 清冷并核实 backing 驻留 → 新建测量 cgroup → 计时”执行。暖态另组。原[缓存隔离与 PFN 实机报告](../IDAX_kernel_check/experiment/report.md)已在当时矩阵做到启动前共享 backing 驻留 0 B，最大 PFN 暂停 849.18 ms。新环境需重新验证，不沿用旧测量值。
5. **消除监控改变生命周期的问题。** 当前 [MonitorPolicy](../../../evaluation/AgentSandboxBench/scripts/monitor_profiles.py) 按标签去重，重复分叉须改为按组、节点、代次及阶段定位。当前 cold 组在校准模式为终点观测保留所有 VM，仅用于诊断。记录 `monitor_pause_ns`、准备时间、census 到 pause 漂移和所有 VM 生命周期。空集 0 与未观测分开。

### 6.2 三种模式分别回答什么问题

| 比较方向 | 能报告的结论 | 必须控制或披露的条件 |
| --- | --- | --- |
| A → C，论文主结果 | 相对上游部署，完整 IDAX 的内存、吞吐、快照和尾延迟变化 | 固定任务、到达、资源和验证规则。列出 VMM、宿主与 guest 内核、tools、I/O 和回收策略差异。结论限于整套系统 |
| A → B，集成影响 | 两种 OverlayBD 运行环境相差多少，原版性能是否被公共改动影响 | 在同一宿主复验，检查实际直接 I/O、FLUSH 语义、气球设备及后台服务。单个补丁的贡献另做消融 |
| B → C，同栈对照 | 同一集成版本下切换根盘存储路径和配套运行时的净变化 | 相同 `build_id`、宿主、VMM、guest 内核、tools、直接 I/O、持久性和内存回收条件。只允许预登记的存储路径与 IDAX 参数差异 |

**单独控制宿主内核。** 采样与上游部署基准使用标准宿主。若 C 需要带 KVM 扩展的宿主，主结果明确标出 A 和 C 的宿主差异。同时在相同硬件的扩展宿主上补跑 A，与 B、C 做同宿主对照。将宿主内核与 KVM 版本写入 `host_id`。分列 A 在两种宿主上的数据，不将扩展宿主上的 A 称为全栈未修改。缺少某组实测时只报告成立的比较。

按任务、组、事件哈希、资源、等待、冷暖、观测轮次和重复编号配对。建议先做 3 个独立采样组，每组选 6 个三方重复，随机排列 `ABC / BCA / CAB / CBA / ACB / BAC` 六种顺序，每个后端各运行 6 次。跨宿主比较按宿主分块、平衡先后顺序。两两报告绝对差和 `100% × (目标值 / 参照值 − 1)`，注明指标的优劣方向，分母为零时只报绝对差。不能把两段百分比相加推算主结果。

[导出脚本](../../../evaluation/AgentSandboxBench/scripts/export_paper_artifacts.py)按比较类型检查有效配置。B → C 缺少同栈证据则拒绝该项归因。A 组不具备的 guest census、分层 PFN 等能力标 `unsupported`，未核实的选项标 `unknown`，不用 0 或真值代填。优先比较共同可测的吞吐、延迟、cgroup 指标和正确性。单侧专有分解单列，不为获取指标给 A 打补丁或替换其 guest 内核。

### 6.3 主结果和可复现性

参照 [FAST ’27 征稿说明](https://www.usenix.org/conference/fast27/call-for-papers)与[制品评审标准](https://www.usenix.org/conference/fast27/call-for-artifacts)，正文包含判定结论所需的关键条件与失败结果，制品提供可独立验证的证据。制品评审为可选流程。以下重复数和容差是本项目建议，需在预实验后、正式矩阵开始前冻结。

| 研究问题 | 最小对比与输出 |
| --- | --- |
| 内存节省在哪里 | 在相同阶段求 VM、RAM 快照和文件 backing 的宿主 PFN 并集，披露去重范围和漏测。分解基础文件、运行期新文件、私有写、匿名页和元数据。另报 cgroup `memory.peak` 与按真实采样间隔积分的 GiB·s，三者分列 |
| 时间与空间代价是什么 | 报工具墙钟、组完成时间、快照阻塞、恢复到可执行、首条工具、尾延迟、CPU、主缺页、实际磁盘读写量、写放大分母、native 与 RAM 快照空间及回收时间。明确分位数样本数，少量样本不作 p99 结论 |
| 同等预算能完成多少工作 | 固定 `memory.max`、CPU、swap、到达和时限，逐档加压，记录完成率、OOM、排队、超时、有效等价轨迹/小时及验证通过任务/小时。最后成功和首次失败共同界定容量，没压到上限只报下界 |
| 哪个机制起作用 | A/B/C 分列，C 再与同栈 Static-DAX、no-handoff、no-zeroed、full-suffix 做单项消融。相同 setup 只执行一次。按实际观测开展多代、兄弟干扰、冷暖与等待敏感性实验，合成压力测试和真实 rollout 分图 |

根据预实验方差预设正式重复数。按独立采样组聚合配对差值与比率，独立组足够时做分层 bootstrap 置信区间。独立组不足就列出每组值和范围。兄弟、单条命令和重复回放均不能冒充独立采样。

报告每项尝试、失败和排除原因，任务失败与系统错误分列。性能统计给出等价配对数，同时保留全部尝试的可靠性和吞吐。对照首次真实采样与标准环境离线回放的动作、终态、并发曲线及时间组成，说明固定轨迹对在线策略反馈的局限。原始命令和记录按授权范围发布，提供任务与源码锁、构建脚本、最小离线示例、硬件要求、复验时间、图表脚本、容差和“论文结论 → 事件哈希 → 实验 ID → 图表”索引。

## 7. 性能退化时如何定位

先在改造前冻结三类参照。保留历史三仓库及其命令哈希作为兼容性回归，保留[内核冒烟摘要](../IDAX_kernel_check/experiment/smoke-summary.json)作为计量回归，再建立不依赖模型的标准 AgentENV 小型固定夹具作为执行器回归。旧容器结果、4 VM 初筛和新 API 组分开存档。新旧口径不同的数字不能直接计算“退化百分比”。

优先在**同一后端上切换改造前后版本**，固定可比的命令、并发、等待和监控。再做 §6.2 三方对照。A/B/C 同步变慢先查共用执行器和宿主。B/C 相对旧版同时变慢先排查集成栈。只有 C 变慢再定位 IDAX 路径。每次只改一个变量，在留出批次复验。

| 观察到的退化 | 先核对的证据 | 下一步修改方向 |
| --- | --- | --- |
| B 相对 A 的读写、快照或 CPU 成本变化明显 | 核对根盘实际打开标志、宿主页缓存、FLUSH 次数与耗时、索引写入和 upper 文件生命周期，先排除宿主差异 | 单独给 B 增设 `body_direct_io=false` 诊断配置。对无开关的 ublk FLUSH、索引 epoch 和 upper 改动分别生成可追溯的消融构建，检查持久性与正确性。变体独立命名，不替换 A/B/C |
| 三组小命令都变慢，guest CPU 近似不变 | 空命令、控制通道往返、队列、输出字节和落盘时间 | 复用连接、缓冲写入、流式截断，移除热路径解释器和同步探针。不得合并原始模型命令 |
| fork 或恢复 p95 上升 | 拆分 seal、handoff、RAM 导出、broker、VSOCK、预取和首条工具。检查大目录下的活跃 inode 数 | 对照 [Rust broker 报告](../rust_broker/experiment/report.md)，优先减少串行等待、批量交接，单独扫描预取预算并同时检查首读缺页 |
| 峰值或 GiB·s 上升、PFN 仍下降 | 逐时段对齐 VM 数、父子重叠、保留快照、预派生、匿名堆、脏页和写回。复查镜像转换是否串入测量 | 先修回收和计量，随后限制无用的预派生、缩短临时缓冲存活、改进写回。用 C4 复验，不用终点 PFN 代替峰值 |
| 共享很快消失或局部写异常昂贵 | 比较 CSV 整体重写与 SQLite 局部页更新，核对实际改写区间、失效页、重读页与主缺页 | 整文件重写按机制边界报告。若稀疏修改也失效过多，检查 [dirty range 合并](../../../idaxfs/linux/idax/native_catalog.inc#L199-L241)，用分散头尾写微基准验证多区间跟踪的收益和元数据成本 |
| 长链空间、写放大或尾延迟恶化 | 分开统计 native 正文、索引、RAM 祖先层、未释放引用、GC 队列及每代搬移字节 | 对照 [fork_compact 实验](../fork_compact/experiment/report.md)，先查泄漏和错误钉住，再比较 selective/full-suffix 与回收节奏，验证旧兄弟仍可恢复 |
| 命中上升但吞吐下降，或验证不等价 | 对齐重做次数、快照成本、恢复等待、输出差异、Shell 状态和后台服务 | 先修状态身份、缓存准入和引用生命周期，限制不确定路径复用。分歧未消除前暂停相关性能结论 |
| PFN 暂停重新超过 1 s 或冷态出现大块驻留 | 核对预备 cgroup、backing 身份、冷页筛选、worker 分块和 Census 时间线 | 复用既有探针池、并行 Census 和暂停外写盘，重跑原规模与扩展规模，保留所有超预算记录 |

正确性、跨分支隔离、重复执行、遗漏等待和资源泄漏按零容忍处理。性能告警建议在试跑前规定相对界限和噪声底线，例如同后端轻量监控相对无可选监控的组历时中位数增加超过 3%，或可比版本的 fork p95 增加超过 5% 时启动排查。先报告样本量、绝对差和不确定性，不能用单轮波动判定回归。**处理真实负结果时保留原始数据，修复后另开版本重跑，不能通过挑任务、删失败或更改切点消除退化。**

## 8. 目录精简和迁移顺序

迁移要同时满足两个条件。构建、测试和运行全程不读取旧子模块，交付提交的 Git 树中也没有 `baselines/`。先保全本地内容，再迁移依赖、移除仓库条目，最后从新检出完成验收。

### 8.1 沙箱目录与构建来源

```text
IDAX_sandbox/
├── config/
│   └── sources.lock.json            上游仓库、提交、资产、工具链和补丁摘要
├── scripts/                         准备、构建、配置和构建清单校验
├── src/                             IDAX 集成代码的维护位置
├── patches/                         集成差异与生成说明，区分补丁输入和生成物
├── vendor/                          可重建，禁止从本地子模块或旧工作树派生
│   ├── agentenv-upstream/           A，干净上游
│   ├── agentenv/                    B/C，同一上游提交加存储与沙箱集成
│   ├── firecracker-upstream/        A，对应上游版本
│   ├── firecracker/                 B/C，集成 VMM
│   └── linux/                       B/C 的 guest 与扩展宿主内核源码
├── build/
│   ├── upstream/                    A 的独立产物和 build-manifest.json
│   └── integrated/                  B/C 的同一套产物和 build-manifest.json
└── runtime/
    ├── agentenv-upstream/<run_id>/  A 采样、参考和测量分别分配 run_id
    ├── overlaybd-preserve/<run_id>/ B
    └── idax-full/<run_id>/          C
```

`vendor/`、`build/`、`runtime/` 沿用 Git 忽略规则。各构建独立持有 `cargo/`、`firecracker-target/`、`kernel/`、`assets/`、`tools.ext4` 与生成源码。每次运行独占配置、home、socket、端口、可写缓存、快照库、句柄和 cgroup。仅允许共享哈希核验过的只读输入。原生快照在本轮管理的文件系统内保留所需共享语义，不能跨模式链接可写文件。

**选用同一份 AgentENV 上游源码。** 建议初始锁定 [kvcache-ai/AgentENV 的 0d9027e](https://github.com/kvcache-ai/AgentENV/commit/0d9027e3c4e3acb1539ff12601372b622512bf55)，在锁文件记录完整提交 `0d9027e3c4e3acb1539ff12601372b622512bf55`。该版本位于本地可选 balloon 开关之前，可直接应用仓库保存的完整存储补丁。两份源码从同一校验过的上游归档分别解出，或从官方仓库独立检出。禁止 `git clone --shared`、`--reference`、指向旧树的 `alternates`、软硬链接或复制本地 diff。已有树与锁不符时另建干净目录，保留原树供审计。

- **A 的构建顺序。** 校验原始树 → 用上游锁文件构建 AgentENV 服务、CLI 和 ublk → 按该提交的 `config/deps_manifest.toml` 固定 KVM 资产和摘要 → 生成清单。该版列出 Firecracker `1.15.1-patch-v1`、内核 `vmlinux-6.1.175` 和 tools `0.1.0`。使用其配套发行物或已核实对应源码的独立构建，注明来源。A 不运行任何 IDAX 补丁、native 导出或 guest 注入步骤，也不要求预先构建 B/C。
- **B/C 的构建顺序。** 同一上游树 → 校验并应用一次 [idaxfs 完整存储补丁](../../../idaxfs/dependencies/agentenv.patch) → 执行 `apply-storage.py`、`apply-agentenv.py` → 构建集成服务与 `idax-native`。另按 [prepare.py](../../scripts/prepare.py) 已固定的 Firecracker 提交 `90288c397d6d3fa576f9d367d997bdeebf835f10` 应用 VMM 改动，锁定 Linux、内核配置及 IDAX 驱动，生成集成内核与 tools。只构建一次供 B/C 使用。
- **避免重复补丁。** [agentenv-native-input.patch](../../patches/agentenv-native-input.patch) 基于 `29360d3`，只保留给旧版本复现。新流程不用它叠加完整存储补丁。`IDAX_sandbox/patches/{storage,agentenv,firecracker}.patch` 是脚本生成的差异，归档或比对即可，不能再应用一次。新基线通过回归后更新差异和来源说明。

**已验证的范围。** 在不含 `baselines/` 的临时目录，用上述官方源码完成 `git apply --check`、完整存储补丁应用和两步 AgentENV 集成脚本。生成的 `storage.patch` 与现有文件逐字节相同，`agentenv.patch` 增删行相同，仅行号和 balloon 相关上下文不同。该版上游模板使用 `ioEngine=0`，冷启动调用 `set_balloon()`，没有本地 `free_page_reporting` 配置键。新模板应去掉这个键，实测 I/O 和气球设备行为。验证尚未覆盖编译、启动、快照或性能。

### 8.2 逐项解除旧路径依赖

| 入口 | 当前耦合 | 迁移要求 |
| --- | --- | --- |
| [prepare.py](../../scripts/prepare.py#L63-L71)、[baseline.py](../../scripts/baseline.py#L24-L30) | 从子模块克隆、复制未提交文件并读取其版本 | 改读源码锁和构建清单。`--flavor upstream`、`integrated`、`all` 分别准备所需输入。缺少锁定资产时明确报错，不回退到本地子模块 |
| [env.sh](../../scripts/env.sh)、[build.sh](../../scripts/build.sh)、[Cargo.toml](../../Cargo.toml) | 共享 `build/cargo`，默认执行全部补丁、内核和 helper 构建 | 按构建类型传递源码和输出根，分开 Cargo target、VMM、内核、布局校验和补丁生成缓存。排除新增上游 workspace。同步修正 [native_runtime.py](../../scripts/native_runtime.py) 与 [main.rs](../../src/storage/main.rs#L3) 的生成文件引用 |
| [build-kernel.sh](../../scripts/build-kernel.sh)、[build-host.sh](../../scripts/build-host.sh) | 集成内核从 `idaxfs/build/` 复制已有 `.config`，依赖旧编译目录 | 固定 Linux 源码、两份基础配置和增量配置，统一输出到 `build/integrated/`。A 只用上游配套内核，禁止为复用探针而换用集成内核 |
| [prepare-assets.sh](../../scripts/prepare-assets.sh)、[build-tools.sh](../../scripts/build-tools.sh#L23-L25) | 从旧容器与 native 工具提取资产，直接复制子模块的 `init` 和 `pivot-init` | A 直接使用锁定的原生 tools。B/C 从集成源码的 `tools-image/` 获取启动文件，只有集成构建可注入 `idax-guest`。固定 `envd`、BusyBox 和基础镜像摘要 |
| [idaxfs/Cargo.toml](../../../idaxfs/Cargo.toml#L15-L18)、[prepare_agentenv.py](../../../idaxfs/dependencies/prepare_agentenv.py) | 独立文件系统的三个可选依赖和旧脚本仍指向子模块 | 沙箱直接用 `vendor/agentenv/storage/`。独立 idaxfs 按同一来源锁在自己的 `vendor/agentenv/` 准备仅含完整存储补丁的依赖，迁移 Cargo 路径。两端共用补丁输入，不让独立原型带入沙箱集成层 |
| [evaluation_runtime.py](../../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py#L101-L129)、[prepared_image_cache.py](../../../evaluation/AgentSandboxBench/scripts/prepared_image_cache.py) | 固定 `idax_root`，向所有后端写扩展键，准备镜像时把 OverlayBD 统一映射到 B | 从当前模式清单解析服务、CLI、内核、tools 和准备实例。A 必须使用 A 准备镜像。准备缓存按模式、构建、镜像 digest、内核、工具和转换参数隔离。移除[实测结果中写死的 I/O 真值](../../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py#L692) |
| [矩阵入口](../../../evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py)、[内核检查](../../../evaluation/AgentSandboxBench/scripts/kernel_capabilities.py)、[导出脚本](../../../evaluation/AgentSandboxBench/scripts/export_paper_artifacts.py) | 单个目标和内核贯穿整个矩阵，跨模式套用同一检查 | 逐个 case 解析目标、内核和能力。`case_id` 与续跑校验包含模式、构建、配置、宿主和事件摘要。按 §6.2 的比较范围校验、统计和出图 |

[旧来源记录](../../../evaluation/AgentSandboxBench/configs/source-revisions.json)只描述历史实验。允许在历史报告中以文本保留旧提交号、路径和结果来源。新流程的源码、资产、运行路径和发布检查统一按新布局解析。

### 8.3 评估目录与旧入口收敛

```text
evaluation/
├── rollout/                    共用后端定义、事件 schema、校验、状态机、AgentENV 操作、Bash 和时钟
├── workloads/
│   ├── tasks/<task_id>/        任务定义、题面、资产锁、验收器和来源
│   ├── profiles/               策略、预算、厂商配置
│   ├── tools/                  采样入口、模型客户端、数据导入与检查
│   └── campaigns/<id>/         冻结清单与可发布的 v2 事件或其内容锁
├── AgentSandboxBench/
│   ├── scripts/                矩阵入口、在线缓存调度、监控、分析与出图
│   ├── configs/                选用的模式、主机与实验参数，引用构建清单
│   └── tests/                  ASB 测试和跨入口回放测试
└── .artifacts/                 离线缓存、私有采样记录、测量结果、清单副本和图表，Git 忽略
```

| 迁移对象 | 处理方式 | 可移除旧副本的条件 |
| --- | --- | --- |
| ASB `configs/workloads/*.json`、任务 `compat/asb.json`、`registry.json` | 以 `tasks/<id>/manifest.json` 和验收器为准，注册表由任务目录生成。迁移镜像、资源、bootstrap、验收与来源引用。保留旧哈希及历史版本定位 | 14 项逐字段对账，18 项严格校验，新增 SQLite 独立验收。先更新 `asb_config_ref`、`source_ref`、导入器及校验规则，不动未迁移的其他兼容配置 |
| `container_driver.py`、ASB `evaluation_runtime.py` 的重复执行逻辑 | 前者的输出处理及测试替身迁入共用包和测试目录，后者抽出 AgentENV 操作。保留服务生命周期、后端能力回读与隔离清理 | 原生快照、持久 Bash、失败恢复通过后删除 Docker 驱动和对应 smoke 路径。测试替身禁止进入正式运行 |
| `live_records.py`、`live_topologies.py`、`live_validation.py`、`think_time.py` | 收敛到共用事件读写、校验及等待策略。旧 `trajectory_step`、`timing_sidecar`、`topology` schema 仅随对应历史数据保留 | v2 可以独立运行，删除正式路径中的重复生成器、旧侧表和隐式 `default_plan` 兜底。公开库导入保持来源可审计 |
| [export_compat.py](../../../evaluation/workloads/tools/export_compat.py)、`import_asb_registry.py`、任务特定旧入口 | 解除正式入口依赖。旧镜像制作和验收函数按实际使用保留，旧入口仅在历史回归确需时归档 | 核对反向引用和 [paper_eval](../../scripts/paper_eval) 的历史复现，三仓库 21 条历史轨迹与 TSV 哈希不变，确认无消费者再删 |
| 旧计划、清单和生成物 | `workloads/README.md` 只讲当前用法，历史计划标明版本，补采清单从来源和就绪情况生成。将评估选型入口统一到 `docs/evaluation/workloads.md` | 更新文档索引、`metadata_refs` 与锁定哈希。原始试跑记录、许可证、失败结果和用户未提交的改动全部保留 |

先列依赖和文件哈希，再切换构建与读写端。原生快照和真实句柄只保留在对应 `runtime/<backend>/<run_id>/` 内，分析侧用逻辑 ID 和摘要关联。共享包须能由所有入口正常导入，更新路径检查、离线门禁与测试夹具。大文件按现有单文件小于 1 MiB 的规则外置并锁定哈希。

### 8.4 从交付版本移除 baselines

当前父仓库跟踪 `baselines/AgentENV`、`baselines/TrEnv-X` 两个模式为 `160000` 的 Git 子模块指针，以及 `baselines/README.md`。根 `.gitmodules` 只注册了这两个子模块。交付时这四项都应显示为删除。仅做空目录、忽略规则或停用子模块初始化仍会把旧指针留给新用户。

1. **保全本地修改。** 先记录父仓库、两个子模块的 HEAD、暂存、工作区和未跟踪文件。检查时 AgentENV 比本地记录的上游分支多 6 个提交，另有 10 个已修改文件和 3 个未跟踪文件。TrEnv-X 有未跟踪的 `.gitmodules`。实施时重新核对，验证 §8.1 的补丁覆盖所需存储改动。缺失部分仅整理为必要的项目补丁和测试，不复制整棵第三方树。保留原检出及其 Git 对象，禁止对含改动的子模块执行强制清理、重置或删除。
2. **迁移所有使用者。** 更新[根说明](../../../README.md)、[文档索引](../../../docs/README.md)、[构建指南](../../../docs/implementation/03-build-and-environment.md)、沙箱和 idaxfs 的说明、夹具及检查脚本。去掉子模块初始化步骤和失效链接。`moti/experiments/` 的三组 TrEnv-X 历史复现脚本、TOML 和 `controller.py` 改为按需读取显式外部目录，校验原提交 `53041d8c924514fca27e363cce7f5af8079267ce`。常规构建、离线测试和 A/B/C 矩阵不拉取或启动 TrEnv-X。保留历史数据与署名。
3. **建立独立交付工作区。** 从项目远端完整克隆 `sandbox`，禁用子模块递归，核对实施起点与远端的差异。按清单带入本次工作所需的已跟踪改动和新增文件，包括经审查的 `evaluation/workloads/`。保留原工作区。核对新检出的 `origin` 及推送地址指向原项目，确认没有额外推送目标。不要在日志里打印带凭据的 URL。
4. **更新发布检查。** [check_layout.py](../../../idaxfs/scripts/check_layout.py) 删除对 `baselines/README.md`、`.gitmodules` 的必需项和子模块链接豁免。保留文档、脚本和历史实验路由检查。在忽略规则和 [check_git_contents.py](../../../idaxfs/scripts/check_git_contents.py) 中补齐 `idaxfs/vendor/` 等生成目录。对暂存树和迁移后的交付提交检查禁用路径与 gitlink，既有历史继续接受原有大小和敏感文件检查。旧提交中存在历史指针不构成重写历史的理由。

以下命令只在上述**未初始化子模块的独立交付工作区**执行一次。先核对四个路径与本节清单一致，确认 `.gitmodules` 没有新增的无关注册项。

```bash
git ls-files --stage -- .gitmodules baselines
git rm --cached -- baselines/AgentENV baselines/TrEnv-X
git rm -- .gitmodules baselines/README.md
git diff --cached --name-status -- .gitmodules baselines
```

仅移走剩余的空占位目录。若发现真实文件，先核对归属并保全。不能把子模块源码改成普通文件、压缩包、指向旧目录的符号链接或已提交的 `vendor/` 副本。旧版复现按历史提交和来源锁定位。

## 9. 实施阶段与退出条件

| 阶段 | 要做的事 | 进入下一阶段前的证据 |
| --- | --- | --- |
| P0 · 无密钥 | 记录分支基点与本地改动，冻结旧结果与输入，锁定来源，按 §8 分拆两套构建并迁移两个子模块的全部调用方，补齐任务输入和验收器 | 在无子模块的新检出分别构建 A 和 B/C，生成两份清单。证明 A 无本项目改动，B/C 产物完全相同。逐任务列出缺口并拒绝未就绪输入 |
| P1 · 无密钥 | 两端共用模式定义、v2 和整轮状态机，使用假时钟、固定回复和测试替身 | ASB 原样读取采样输出。覆盖 §3 示例、重试、多调用、零工具终止、截断、前缀计费、重复路径、跨轮误分叉、删改事件和并发释放。非 A 采样、错配清单、跨模式续跑均被拒绝 |
| P2 · 无密钥 | 先在 A 验收原生快照和持久 Bash，再用同一冻结夹具逐一实测 A/B/C | 每种模式各自完成父子与孙代恢复，检查状态连续、写入隔离、实际根盘与构建身份。模拟中断、取消和磁盘不足，确认无 VM、ublk、进程、租约或凭据残留 |
| P3 · 无密钥 | 实现独立组、setup、主干分支、TVCache 和 Beam，MCTS 单独验收。完成开销、三方比较、导出与目录迁移测试 | 核对每个分支、评分及计数。8 个独立请求只形成 8 个样本，1 个 setup 父加 8 个孩子也只形成 8 个条件样本。校准与性能轮分离，缺失能力不会被统计为零，同栈条件不符时拒绝归因。候选树通过无子模块检出和仓库布局检查 |
| P4 · 等待提供 DeepSeek API | 只在 A 显式开启小额试采，先 HF 和 C4，补 Xarray。按组冻结命令、真实等待、任务回报及故障，立即在全新 A 实例离线复验 | 逐事件核对真实与回放，公布首个偏离点、可复现比例、分支多样性、费用、有效并发和等待组成。缺 API 时停留在 P3，禁止自动改用 OpenAI |
| P5 · 正式测量 | 冻结任务、预算、容差和批次，完成 A/B/C 平衡矩阵、宿主对照、回归定位和制品打包 | 无 API 密钥、无子模块即可复验核心图表。分列 A → C、A → B 和 B → C 的配对数据、证据、异常和未覆盖项 |
| P6 · 提交并推送 | Codex 按 §10 完成暂存审查、提交、独立复验、推送与远端核对 | `origin/sandbox` 与交付 SHA 一致，全新克隆干净，无 `baselines/`、子模块指针、私有数据或构建产物 |

**独立构建与切换的验收方法**

1. 在临时目录导出不含 `baselines/` 与 `.git/modules/` 的项目源码，禁用旧 `vendor/`、`build/`、运行目录和本地对象缓存。只按源码锁拉取或导入已核验的离线包，分别验证 A 独立构建、B/C 独立构建和两者共存。核对 `cargo metadata`、Git 对象来源、真实路径及构建与测试的文件访问记录。发现回读子模块或旧产物即失败。
2. 依次运行 A → B → C → A。确认首尾 A 的构建与有效策略一致、运行目录不同，B/C 构建相同而根盘路径不同。每次先验证镜像准备和服务身份，再回放同一事件文件，最后查快照、设备、进程与挂载残留。
3. 在测试副本中故意交换二进制、修改清单、向 A 注入扩展键、复用另一模式的缓存或快照句柄、改变构建后请求续跑。每种情况都须在使用错误资源前被拒绝并给出原因。故障注入与文件访问跟踪不进入性能轮。

**改造前的离线基线。** 2026-12-12 在当前工作区复核，18 项任务的严格来源检查通过，采样器 88 项、ASB 283 项测试通过。ASB 的 [文本编辑测试](../../../evaluation/AgentSandboxBench/tests/test_text_editing_schedule.py#L75) 有未关闭文件的 `ResourceWarning`，可在整理测试时修正。没有启动真实 VM 或发起模型请求。

可从仓库根目录运行以下检查，分别使用 workloads 虚拟环境和 ASB 已安装依赖的 Python。实施时把 v2 跨入口测试纳入同一套门禁。

```bash
py=evaluation/workloads/.artifacts/venv/bin/python
"$py" evaluation/workloads/tools/validate_workloads.py --strict --all --verify-raw
"$py" -m pytest -q evaluation/workloads/tools/tests
bash evaluation/AgentSandboxBench/scripts/check-platform-offline.sh
git diff --check
```

`--verify-raw` 需要本地已锁定的原始数据缓存。上述旧检查只能证明已有路径未被破坏。改造验收以 P0–P3 的独立构建和三种模式实机证据以及 P4 之后独立保存的真实采样和验证报告为准。

## 10. Codex 提交与推送

完整计划在 P5 验收通过后进入 P6，直接提交并推送，无需再次请求常规提交或推送确认。若实施任务明确只交付无密钥改造，则在 P3 验收通过后按同一流程交付代码，并注明 P4、P5 未执行。缺少密钥本身不会触发提前推送。只更新 `sandbox` 分支，不推送子模块、其他分支或标签，不合并到 `main`，不强推、不改写历史。

### 10.1 暂存与审查

- 实施前记录 `sandbox`、项目远端、`origin/sandbox` 的起点 SHA 和已有改动。推送前核对远端与待发布的完整提交范围。只纳入本次改造，既有无关改动保留在原工作区。默认将路径迁移、调用方、移除子模块和检查更新组成一个可独立检出的提交。更新[改造索引](../README.md)和精简验收报告，注明已实测范围、失败项及复现命令。
- 按路径显式 `git add --`，同一文件有无关改动时按块选取。禁止 `git add -A`、`git add .`、`git commit -a` 或强制加入忽略文件。检查暂存差异、所有新增文件及提交范围内的凭据和敏感内容。`baselines/` 只允许 §8.4 的删除记录。禁止提交模型密钥、私有会话、未脱敏轨迹、原始运行日志、镜像、快照、缓存、编译产物及外部源码副本。可发布的轨迹须完成授权和脱敏审查。
- 执行 §9 的测试和[仓库发布检查](../../../docs/implementation/03-build-and-environment.md)。当前工作区的 `check_layout.py` 已报告 42 项问题，其中原提交 `9e5193ca` 的独立检出有 31 项。修复交付树中的失效链接，包括旧实验文档、迁移的 workload 说明和子模块入口。不能通过跳过检查或扩大豁免范围让结果通过。

以下示例适用于从最新远端提交开始、一次提交交付的流程。用 `git write-tree` 生成候选树，再检查树中的禁用路径和子模块指针。这样可以正常提交删除记录。

```bash
set -euo pipefail
test "$(git branch --show-current)" = sandbox
git fetch --no-recurse-submodules origin refs/heads/sandbox:refs/remotes/origin/sandbox
test "$(git rev-parse origin/sandbox)" = "$(git rev-parse HEAD)"
git diff --cached --name-status
git diff --cached --check
git diff --check
python3 idaxfs/scripts/check_layout.py
python3 idaxfs/scripts/check_git_contents.py --index
tree=$(git write-tree)
test -z "$(git ls-tree "$tree" -- baselines .gitmodules)"
git ls-tree -r "$tree" | awk '$1 == "160000" {print; bad=1} END {exit bad}'
```

### 10.2 提交、复验和推送

完成差异审查和全部检查后，在同一交付工作区和 Shell 中执行。若远端已有新提交，先取回并核对差异，在最新基点安全整合本次工作，再运行受影响的验收和发布检查。只发布已审查的提交。

```bash
git commit -m "Unify AgentENV evaluation and remove baseline submodules"
candidate=$(git rev-parse HEAD)
test "$(git rev-parse 'HEAD^{tree}')" = "$tree"
python3 idaxfs/scripts/check_git_contents.py --rev HEAD
python3 idaxfs/scripts/check_git_contents.py --all-history
git diff --check origin/sandbox...HEAD
git log --oneline origin/sandbox..HEAD
test -z "$(git status --porcelain=v1 --untracked-files=all)"
```

**推送前必须验证实际提交。** 在仓库外使用 `git clone --no-local --no-recurse-submodules --single-branch --branch sandbox` 从交付工作区克隆到新的临时目录。核对 SHA，确认无 `baselines/`、`.gitmodules`、子模块对象依赖和本地构建缓存。用锁定输入重跑布局检查、从零构建、离线测试和 A/B/C 固定夹具验收，验证已发布数据可在无 API 密钥下复验。若本地文件缺失导致失败，修复来源或清单后重验。禁止把本机产物补进提交。

```bash
set -euo pipefail
test "$(git branch --show-current)" = sandbox
test "$(git rev-parse HEAD)" = "$candidate"
test -z "$(git status --porcelain=v1 --untracked-files=all)"
git -c push.followTags=false push --recurse-submodules=no origin "$candidate:refs/heads/sandbox"
remote_sha=$(git ls-remote --exit-code --refs origin refs/heads/sandbox | cut -f1)
test "$remote_sha" = "$candidate"
```

**完成判据。** 从项目远端重新克隆 `sandbox`，禁用子模块递归。要求远端与本地 SHA 相同，提交树无 `baselines/`、根 `.gitmodules` 和模式 `160000` 条目，工作区无待提交或未跟踪文件，布局与内容检查通过。回报分支、提交 SHA、验证结果、未执行项及本地保留改动的位置。遇到认证失败、分支保护或无法安全解决的冲突时，保留已完成的工作，说明具体阻塞和远端状态，不能将本地提交报告为已推送。
