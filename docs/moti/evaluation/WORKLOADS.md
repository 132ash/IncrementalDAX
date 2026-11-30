# 应用负载与 trajectory 选择

**选择依据是状态生成、后缀读取和分支共读，而非文件目录大小或单 VM 的缓存峰值。** 建议先用 8 个种子任务完成系统比较，同时对外部全部 10 个任务保留筛选记录；随后增加未参与调优的任务，避免把少数固定轨迹称为代表整个 agent RL。

## 1. 两类现有输入

### 本地 motivation 轨迹

| 输入 | 用法 | 边界 |
| --- | --- | --- |
| Prettier #6604、Xarray #6992、Sphinx #7590 的 Exp3 | 三个完整修复任务回归；已有七条路径可直接支持不同 suffix | 由模型采样后冻结，分支点由实验者指定；不是训练后的 RL policy 或生产 fork trace |
| Prettier #14400 的 Exp1 | 新 adapter 的 26 步兼容性 smoke | 只覆盖一个任务，不替代主套件 |
| Prettier #6604 的 Exp2 | 连续 checkpoint 的历史回归 | 人工整理的 4×8 动作，与 Exp3 输入不同 |

来源：[本地任务索引](../workload/README.md)、[Exp3 调度定义](../../motivation/experiments/exp3-RL-fork/README.md)。Exp3 的 GRPO / BPO / TVCache 实际执行 segment 分别是 35、17、13 或 17；跨调度比较既改变执行量也改变调度，不能把差额归因给文件系统。主比较在**每个固定调度内**替换 O/NB/B/I。

最新性能负载主要是 Xarray 的导入、grep 和局部 groupby 测试，并非三个完整修复任务。Xarray 已用于布局和参数选择，应列作 development workload；Prettier、Sphinx 用于跨运行时回归，新外部任务用于主要泛化检查。[现有实验设置](../../incremental-dax/performance/CONFIGURATIONS.md)

### 外部 AgentSandboxWorkloadResults

本次核对固定到提交 `cbe767b2aa23ceb59875b1cb0a7a6141c749312a`，使用其 [primary run 清单][runs]，没有混入旧 Podman、v1 轻量采集或诊断失败批次。依据 [summary.json][summary] 重算得到 652 次工具、662 个文件边界、452.604 s 扫描；每个任务只有一次主运行。

原测量为 2 vCPU，通常 8 GiB guest RAM，CompCert 为 32 GiB。下表“驻留峰值”是冻结业务进程后，对可通过路径找到的根文件系统普通文件进行 mincore 扫描所得的**边界最大值**，不是连续峰值、唯一宿主物理内存或 DAX 可节省量。当前系统配置与原实验不同，原时延只用于理解轨迹，不能作新系统的性能 baseline。[原测量协议][protocol]

| 外部任务 | 调用数 | 原工具合计 s | 文件驻留边界峰值 MiB | 当前实际内容 / 验证 | 本计划取舍 |
| --- | ---: | ---: | ---: | --- | --- |
| build-cython-ext | 83 | 175.91 | 186.9 | pyknotid 原生扩展构建、修复、导入；两轮各 18 tests | **主套件**：小工作集、原生编译与动态库加载 |
| reshard-c4-data | 36 | 39.58 | 1740.6 | 9,898 文件、约 779.6 MiB 输入；压缩、解压、结构与内容验证 | **主套件**：分支前生成 shard 后再读取；错误归档路径单列 |
| hf-model-inference | 11 | 89.61 | 764.3 | CPU DistilBERT、模型下载、Flask 和少量 HTTP 请求；正负样例验证 | **条件扩展**：需先证明实际权重格式和文件/匿名参数占比 |
| mozilla__pdf.js-20957 | 5 | 244.47 | 544.9 | npm 安装和两轮 CLI 测试；每轮 1127 specs、0 failures、56 pending | **主套件**：环境构建后依赖复用；不是完整 issue 修复或 PDF 渲染 |
| apache__logging-log4j2 | 10 | 249.89 | 534.0 | 持续 Bash、JDK 切换、Maven 编译；跳过测试，附加检查器 141 | **备用 Java 家族**：保留成功编译和原检查失败的区别 |
| large-scale-text-editing | 50 | 338.45 | 134.9 | 百万行 CSV，多次变换与字节比较；原 benchmark 判题失败仍保留 | **主套件边界任务**：小缓存、读写和中间文件；不宣称 benchmark 成功 |
| count-dataset-tokens | 16 | 112.61 | 500.5 | 实际计数 26 行，结果 79,586；多数环境工作是安装/下载 | **补充/校准**：不能标成大规模数据扫描 |
| matplotlib__matplotlib-24177 | 95 | 61.11 | 146.8 | 小补丁与局部测试，最终 60 passed；不是全套测试 | **观察器校准、未训练回归**：不以受扰动总内存作为筛选依据 |
| django__django-16819 | 28 | 11.06 | 36.4 | 原模型超时轨迹；本次只做语法检查 | **观察器校准、低需求边界**：不能用原 reward 代替修复正确性 |
| compile-compcert | 318 | 2010.08 | 1950.1 | Coq/OCaml/CompCert 准备、后台构建、轮询及编译运行验证 | **主套件**：长状态历史和工具链复用，保留等待/异步语义 |

表中数值来自 [primary 汇总][summary]；验证范围和任务来源见 [workloads.json][taskmeta]。任务级初筛与原作者建议大体一致，但本计划额外保留文本编辑作为低收益边界，并将 Matplotlib 用于独立回归。[外部初筛说明][screening]

## 2. 原数据中影响实验设计的四个事实

### 扫描会改变后续执行条件

外部采集冻结业务 cgroup，不冻结 guest 内核；全根目录扫描会装入元数据并影响回收。Matplotlib 首次业务前的扫描期间，nonfree 变化约 +428.55 MiB，Slab 约 +303.96 MiB。它是扫描前后观测，不能直接当作因果扣除项。共有 5 个边界标记为 PARTIAL；CompCert 占 4 个、Cython 占 1 个。[结果限制][limits]

因此新主实验禁用逐工具全树扫描，另跑无扫描 / 等时等待 / 原扫描三组校准。等待与扫描都可能让异步构建和回收推进；仅从工具计时中扣除扫描时间不能恢复无扰动条件。PFN、FIEMAP、详细文件访问归因也安排独立批次。[测量协议](METHODOLOGY.md)

### CompCert 的长时间主要不能解释为前台文件操作

其 [phase-summary][compcert-phases] 中 `wait_or_inspect` 为 1325.338 s，占工具合计 2010.084 s 的约 65.9%；此外另有 129.561 s 的异步依赖等待。等待窗口内仍可能有后台编译，不能当作全机空闲，也不能把它全部从主墙钟删除。

原轨迹有 9 处异步完成依赖，见 [barrier 定义][barriers]。主结果保留原 sleep、轮询和依赖；可另报告“事件完成即推进”的派生轨迹，用不同 ID、重新验证并单独成图。不要把异步 launcher 的返回时间当成构建完成时间。

### 大驻留不等于新增历史读集

C4 最大驻留点包含损坏归档测试；HF 模型目录下载了多个格式，实际推理不一定读取全部；PDF.js 中浏览器下载缓存不一定被 CLI 测试使用。当前 IDAX 默认对**未训练且小于 512 KiB 的文件走普通缓存**，npm 包、头文件、Coq 产物可能有大量不合格小文件。

每任务需要测“实际 suffix 读字节中的基础 / 历史 / 私有占比”，以及其中可直接映射的比例。不能因为存在 node_modules、`.vo` 或模型目录，就默认这些内容全部进入 DAX 共享。阈值敏感性在独立消融中进行，主策略不能按测试任务的收益逐个调参。

### 公共仓库还不是完整离线重放包

当前提交已经包含 primary run 的命令清单、runner 和结果，但命令会引用 `/probe/input/*.payload`、异步脚本等文件。完整 `replay-inputs.tar.gz`、部分 payload、镜像层与完整日志不在公开 Git 中；[materialize_replay.py][materializer]明确检查 10 个私有归档包。部分上游依赖也未形成封闭离线快照。[数据范围][data-sources]

因此可以立即做命令/数值审计，不能宣称“clone 后即可完整重放”。下一阶段先取得原固定输入包，或从固定上游恢复缺失内容并建立新的验证版本；这两种输入来源必须区别记录。文档的旧概述与当前文件覆盖有差异时，以实际文件及 materializer 依赖核验为准。本次只读取公开材料，没有访问 cpu-15 私有归档。

## 3. 推荐的具体切点

这些是**候选 benchmark 切点**，不是从生产 RL controller 观测得到的 fork。先核对该边界上的后台任务、挂载和完整状态，再冻结用于成对回放。相同后缀的多副本属于机制校准；有不同决策的分支另行采集。

| 任务 / 具体边界 | 前缀生成的状态 | 后缀与应验证的历史读取 | 关键约束 |
| --- | --- | --- | --- |
| PDF.js：步骤 1 `npm ci` 后，步骤 2–5 | 新安装的 npm 依赖及安装缓存 | 两轮 `gulp unittestcli` 是否实际重读封存依赖；按包/文件范围归因 | 原 5 步不拆分；基础输入不能预装这轮本应生成的依赖。可另以步骤 3 后作为 build 产物切点 |
| C4：步骤 25 后，步骤 26 起 | `/tmp/c4out` 中新生成的 `.rshard` | 解压读取历史 shard，并写出分支私有文件；同时保留基础输入验证的读取 | **必须使目标 `/tmp` 位于可封存文件系统**。不能用第 30–32 步损坏归档峰值替代正常共读集 |
| CompCert：步骤 257 后、异步步骤 258 前 | 已可工作的 Coq 工具链、安装树和源码 | 后续证明/编译实际读取哪些历史 `.vo`、库和工具程序 | 先检查先前异步任务完成；步骤 258 的脚本 payload 是恢复输入前置条件 |
| CompCert：步骤 311 后、步骤 312 起，次要切点 | 最终编译器和库 | 编译、运行及检查重读生成的编译器；用于较短 suffix 和旧切点恢复 | 先前后台测试完成；不能把全部源码/构建树大小算作 suffix 读集 |
| Cython：步骤 81 后、步骤 82 测试 | 原生扩展、安装包和修改代码 | 两个上下文下的测试与 `.so` 加载 | 核验动态库实际路径；小于阈值的文件按真实策略计入普通缓存 |
| 本地三个 Exp3 任务 | 已冻结主干第 2 / 第 4 segment 的状态 | 使用现有不同 suffix；分别测早期/后期历史页贡献 | 明确实验者指定切点；保持原非零退出与 patch/oracle 验证 |
| 文本编辑 | 原 50 步完整轨迹优先；judge 切点取最终输出完成处 | 固定校验后缀；观察低共读或短寿命时的净成本 | 不人为增加大输入/重复扫描来制造收益；新增 verifier 是派生场景 |

具体步骤核对：[PDF.js 命令][pdf-commands]、[C4 命令][c4-commands]、[CompCert 命令][compcert-commands]、[Cython 命令][cython-commands]。例如 C4 第 33 步同时包含压缩、解压和验证；主 replay 不在该命令内部插 checkpoint。若需拆分，另定义派生版本并验证 shell、失败和持久化语义。

### `/tmp` 与文件状态范围

C4、CompCert 的关键产物大量位于 `/tmp`。现有 TrEnv-X motivation 曾把它作为独立 tmpfs 归档恢复，这些页不能算作 IDAX 历史层。主同栈实验对所有系统采用一致、可封存的任务挂载；尽可能保持原路径。若需将 tmpfs 改为持久挂载或迁移路径，记录为相同的 benchmark 适配，并另给原挂载行为的结果。不能只修改 IDAX 一方。

## 4. 应用主矩阵及扩展

第一阶段固定 8 个种子任务：本地 Prettier / Xarray / Sphinx，加 C4 / CompCert / PDF.js / Cython / 文本编辑。前四类提供真实不同 suffix 或新增历史文件，最后两类防止只展示大共享集。

主表仍逐任务报告，不按耗时将 CompCert 的 318 次调用当成 318 个独立 workload。Xarray 单列为调优任务，其他新任务形成未调优组。HF、Log4j、Matplotlib、Django、token 计数的筛选及失败结果保留，不因收益小而从 artifact 消失。

投稿前建议扩展至至少 20 条独立任务轨迹，覆盖至少 6 个代码库/应用家族；优先在现有来源中增加新 issue / task，而不是多次重放同一任务充数。目标数是采集计划，当前尚未具备这些输入。每个主要家族尽量有 3 条任务；无法达到时报告实际覆盖，限制泛化表述。

筛选在运行 IDAX 性能之前完成：按输入可取得、状态语义可支持、正确性可检验和访问类型分层；记录排除原因。可以按 pilot 测得的共读量分桶，但须保留低共读桶，不能以收益为入选条件。

## 5. 从工具轨迹到 rollout 场景

| 场景 | 事件来源 / 执行方式 | 可以声称的结论 |
| --- | --- | --- |
| Serial | 完整工具轨迹，无中途 fork；另区分无 checkpoint 和逐状态改变 checkpoint | 单实例代价、零共享边界、普通保存成本 |
| Root fanout | 同一模板创建多个 rollout，不复用任务中间生成状态 | 基础共享与 RAM CoW；是增量方法必须面对的低增量场景 |
| Prefix fanout | 已有多路径取真实分歧点；新任务先用上述合法切点做固定 suffix，之后采集不同延续 | 相同事件下的条件收益；相同 suffix 不宣称代表真实探索 |
| Terminal judge | 轨迹产生最终结果后，派生固定验证环境 | 结果状态隔离与短寿命读取；judge 数为实验参数，不宣称生产频率 |
| Tree / MCTS | 优先导入 DeltaBox AE 的状态管理事件或实际运行 controller；保留选择、保存、恢复、淘汰事件 | 回退到旧切点、历史寿命与控制器集成；只读取工具列表不足以恢复树 |
| TVCache | 固定相同 LPM、缓存容量、snapshot policy、miss 和淘汰事件，再切换后端；随后做在线版本 | 文件系统收益与工具结果复用收益分离 |

不得将一条线性轨迹复制 N 份称为 N 个独立 agent 决策。新不同 suffix 可由模型从同一已验证切点采样一次并冻结，至少记录模型、提示、采样配置、工具反馈、终止条件和分支 oracle；所有后端重放同一数据。采样费用和推理时间单列，不混入固定工具 replay。

新 controller 事件至少包含：`task_id, trajectory_id, event_id, parent_id, checkpoint_id, reason, fork_point, n_children, retained_snapshots, release_event, tool_sequence, state_contract`。并发存活数由事件时间线计算，不由逻辑路径数推断。在线实验还保存 arrival、queue、cache hit/miss 和 snapshot readiness。

## 6. 轨迹适配与正确性准入

1. **输入封闭。** 固定镜像、源码、依赖包、模型 revision、payload、工具 wrapper 和验证器。需要安装的包放入只读本地 mirror，仍在前缀执行原安装；不能直接烘焙成 base 后再声称增量共享安装结果。
2. **执行语义。** 持续 shell 保留 cwd / env；异步任务保留 PID 关联、退出和完成依赖；read/write 工具执行真实字节操作。当前简单 `agent-action` 不自动满足所有这些要求，需要 adapter。
3. **失败语义。** 区分原 agent 的探索失败、固定参考 replay 的退出码、新平台失败。以已核对参考 replay 为对照，保留公开原始差异，不强行要求所有命令退出 0。
4. **checkpoint 一致性。** FS-only 场景只在所有相关写入/后台任务满足契约的边界保存；有活跃后台状态则用 full-state 或标记不支持。不能悄悄杀掉后台进程让某系统通过。
5. **业务正确性。** 字节、目录结构、相关测试与应用输出分别核验；回放一致不等于 benchmark solved。新追加官方测试与原工具窗口单列。
6. **计时。** 保留模型、网络、工具前台、后台等待、checkpoint、恢复、校验和清理各项；完整墙钟直接测，不能把有重叠的动作累计相加。

[runs]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/provenance/agentenv-runs.json
[summary]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/summary.json
[protocol]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/docs/agentenv-measurement.md
[taskmeta]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/experiments/container-screening/workloads.json
[screening]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/docs/paper-workload-screening.md
[limits]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/docs/agentenv-results.md
[compcert-phases]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/compile-compcert/runs/compile-compcert-20261025T060658Z-978362/phase-summary.csv
[barriers]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/experiments/agentenv-memory/async-completion-barriers.json
[materializer]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/scripts/materialize_replay.py
[data-sources]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/docs/data-and-sources.md
[pdf-commands]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/mozilla__pdf.js-20957/runs/mozilla__pdf.js-20957-20261025T070430Z-983806/replay-inputs.json
[c4-commands]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/reshard-c4-data/runs/reshard-c4-data-20261025T054616Z-971984/replay-inputs.json
[compcert-commands]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/compile-compcert/runs/compile-compcert-20261025T060658Z-978362/replay-inputs.json
[cython-commands]: https://github.com/RyanShen30/AgentSandboxWorkloadResults/blob/cbe767b2aa23ceb59875b1cb0a7a6141c749312a/results/agentenv/build-cython-ext/runs/build-cython-ext-20261025T071113Z-985082/replay-inputs.json
