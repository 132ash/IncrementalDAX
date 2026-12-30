# 如何选择能检验增量共享的任务

[返回评测指导](README.md#1-端到端实验) · [现有图与任务](../workloads/README.md) · [历史候选](../../docs/evaluation/archive/planning/candidates.md) · [早期试跑](../../docs/evaluation/archive/planning/pilot.md)

**当前选题先看真实 BPO。** [C4 与 Maven](../test1-e2e/NEXT.md#1-先复查现有两题)分别提供大分片共读和长工具序列参照。优先寻找同时具备这两个特征、经过局部改写仍要重读旧版本的工作负载。优先区分同父继承和[跨父快照重读](../test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md#2-bpo-揭示了两种共享机会)。用[逐候选记录](../test1-e2e/NEXT.md#3-用同一张表选题)核对父代写入、后继读者、分叉后的实际工作和反馈可复现性。保留弱共享和失败分母，再按[现行方法](../test1-e2e/README.md#现在怎样采样和回放)做系统对照。下文的五图和受控图保留原批口径。

**先找产物，再找消费者。** 一次安装留下的依赖树若被四个后继加载，比四个叶子各自写出更大的临时目录更能检验增量共享。还要查父 RAM 快照是否已经覆盖这些读请求。以下把选题线索、共读机会和实测收益分开。

受控测试见[八任务 GPT 图](../../improvements/rollouts/controlled/gpt/WORKLOADS.md)。早期[六题十八图](../archive/workloads/README.md#运行图)的筛选依据见[单轮选型](#单轮选型)。设计新对照见[缓存热度变化与跨代共享](cache-reuse.md)。下文的五图缺口与候选表保留早期选型依据。标准 C4 各路读取同一份语料并输出分片目录，另有[四次发布变体](../archive/workloads/README.md#c4-四次发布实验)观察换阶段后不再读取的正文和跨根共同需求。

## 从五张冻结图定位缺口

下表复算自[标准 KVM 单轮初测](../../improvements/agent-rollout/results/ACCEPTANCE.md)，零模型等待，每图每系统一次。A 为上游 AgentENV，C 为显式选择的 IDAX 组合。写入列只看 A，避免按 C 的收益排列任务。

| 图 | 工具数 | 保存数 | A 动作期间根盘写入 MiB | 其中保存路径写入 MiB | 整组峰值 GiB，A → C | 工具 P95 ms，A → C |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Xarray BPO | 104 | 2 | 25.04 | 9.31 | 4.77 → 2.53 | 3,920 → 3,930 |
| Django PATR | 39 | 7 | 3.98 | 3.80 | 4.00 → 3.72 | 1,559 → 901 |
| Django TVCache | 136 | 2 | 20.45 | 0.00 | 2.25 → 2.16 | 3,112 → 1,389 |
| Ruff BPO | 90 | 4 | 16,184.55 | 2,137.98 | 30.50 → 27.86 | 24,157 → 16,637 |
| Ruff PATR 长图 | 44 | 8 | 13,831.46 | 5,593.15 | 30.50 → 18.22 | 24,313 → 17,377 |

**如何复算。** 在[动作表](../../improvements/agent-rollout/results/tables/actions.csv)按图汇总 `A_write_B` 并除以 2²⁰，含评分、终验和产物动作。用[保存表](../../improvements/agent-rollout/results/tables/saves.csv)中过滤为 A 的 `(graph, wave, branch)` 集合再筛一次，得到有保存的路径写量。工具列合并 `FIRST_TOOL` 和 `TOOL`，分别对 `A_ms`、`C_ms` 取第 ⌈0.95 × 工具数⌉ 小的值，四舍五入至毫秒。峰值取[整图表](../../improvements/agent-rollout/results/tables/graphs.csv)。各图预算不同，只做行内配对。

- Django TVCache 两条保存路径在动作窗口内均未观测到根盘写入。缓冲写可能到冻结时才落盘，不能据此断言没有新页。建议先补 Ruff TVCache，核对 Cargo 构建后另一路是否实际读了该版本的产物。
- Ruff BPO 的保存路径只占全图动作写入量的 13.21%。另一次[短片段追踪](../../improvements/standard-kvm/results/EVIDENCE.md#父代修改页的去向)中，父代 431,985 个修改页只有 37,743 页被一个后继成功读到。要证明跨分支共享，还需找到第二个读者。两个批次不能合算复用率。
- Xarray 在这次观察中峰值更低，工具 P95 略高。保留这类结果，分别解释内存、工具时延与整图墙钟。

## 早期补图候选

**第一组沿用现有任务定义。** 依次考察 Ruff TVCache（宽 8）、Django BPO（宽 8）、Ruff 普通 PATR（宽 4）。依照[采样策略](../archive/workloads/search.py)、[前缀规则](../archive/workloads/online.py)和[决策审计](../workloads/runner/decisions.py)冻结。记录开场是否由策略指定、实际命中及提前终止。Ruff 初态保留编译器和离线依赖，核对[启动断言](../workloads/graphs/ruff.input.json)要求的 `target` 尚不存在。

**第二组检验能否跨任务复现。** 优先接入 PDF.js 的依赖安装与测试，再用独立的 JVM 任务验证。下列都是候选。已有单线公开轨迹只说明可能出现的工具阶段，移植后需要真实的分歧、后继动作和可核验的反馈，多代选择还需评分。手工派生的图单独用于受控实验。

| 候选与策略 | 观察哪个自然边界 | 核验与可能的反例 |
| --- | --- | --- |
| [PDF.js #20957](../../docs/evaluation/archive/planning/candidates.md#L119-L128) · TVCache、BPO | `npm ci` 产生 `node_modules`，后继在不同修复、转译与 CLI 测试中读取 | 锁定仓库、依赖、测试阶段及预期失败。若前缀直接返回测试结果，核实后继是否仍读模块 |
| [Log4j2](../../docs/evaluation/archive/planning/candidates.md#L97-L107) · 多代选择、BPO | 环境修复后留下 JDK、Maven 缓存和模块产物，后继继续改动与编译 | 核对 Java 版本、会话变量、编译结果。跳过测试的编译只算编译成功。逐代评分需新增真实检查，JVM 私有堆另计 |
| [HF CPU 推理](../../docs/evaluation/archive/planning/candidates.md#L108-L118) · TVCache | 运行时落盘的权重由后继加载，区分文件映射和进程堆继承 | 固定权重摘要、API 输入输出、后台进程与退出检查。仅统计实际触及的权重页，镜像内另有一份源文件时单列 |
| [SQLite_494](../../docs/evaluation/archive/planning/pilot.md) · 多代选择 | 一代局部更新并提交，后继查询、继续修改不同范围 | 按根核对事务结果、旧值与日志。把预装库的未改页与运行时改写页分开 |
| [C4 重分片](../../docs/evaluation/archive/planning/candidates.md#L86-L96) · BPO 反例 | 共同输入之后，各叶子分别写出分片 | 核验恢复后目录、内容摘要及大小约束。叶子私有输出照常计成本，只有后继真实读取才计复用 |

各系统使用内容相同的初态和离线输入，记录哪些字节已经预装、哪些是本次任务生成的。安装包可预置，运行期安装或构建仍计时。禁止把已有产物移出原镜像来扩大写量、追加读命令或为增加复用移动真实切点。若要比较预装与运行期生成，另建一对受控图，核对最终产物相同，分别报告准备成本、生成成本和相同后缀的执行成本。

## 从写入到实际共享

**每个切点留一行记录。** 以不可变来源身份、来源代次和页偏移识别版本页。用各根索引追溯同一来源，跨根继承不重复计新增。对部分覆盖、换源和压实搬迁单独跟踪。文件名相同、逻辑块号相同、内容哈希相同都不足以认定映射到同一宿主页。

| 步骤 | 度量与分母 |
| --- | --- |
| 1. 写了多少，留下多少 | 分列成功写入字节、切点前已删除或覆盖字节、封存后仍可达的本代新增版本页集合 Δ。重复写同一页只保留切点的最终版本。正文、索引、日志分开 |
| 2. 谁还需要这些页 | 对 Δ 中每页 p，在该根被后继使用期间统计首次私有改写前实际读过该版本的不同后继 VM 数 k(p)。同一 VM 重读只计一次。区分成功 read、mmap 需求触页与预读，预填和交接不计需求 |
| 3. 多大比例有复用机会 | 在可完整追踪的整页上，新增共读率为 k ≥ 2 的页数除以可追踪 Δ 页数。另报共读 MiB 和 `4 KiB × Σ max(k(p) − 1, 0)` 的重复需求量。对基底、较早祖先也算重复需求量。三者之和作为运行期来源占比的分母，分子取本代与较早运行期祖先之和 |
| 4. 能否同时节省内存 | 分开统计跨批读、同波读和实际同时驻留。按是否继承父 RAM 热页分层。在同一采样点核对至少两路仍映射的同源页，报稳定同帧页数 / 可验证共同页数、不同宿主页框数和回收后重读结果 |

例如一代留下 100 MiB 可追踪新页，其中 40 MiB 各有三路读取，其余只被一路读取。共读率为 40%，重复需求量为 80 MiB。若三路先后运行，或已从父 RAM 继承相同物理页，新增内存节省可能接近零。可在[独立诊断](cache-reuse.md)中比较按需增量映射 M 与仅基底映射 S。当前 GPT 的 S/I 配对同时改变了交接和定向归还，无法单独估计按需映射的贡献。

**如何入选。** 新候选先各取一张可审计图做诊断，按同波增量重复需求量和运行期来源占比分层。两者都高的优先作为增量案例，写入多但共读少的作为私有输出案例，基底重复需求占优的作为静态共享案例。公布全部候选的原值和覆盖率。若没有高复用任务，报告缺口，保留完整轨迹，不用合成压力结果替代。

**覆盖范围决定结论。** 同一页跨波或跨根汇总时按来源和读者去重。尾页、缺失事件、未归因来源和观测覆盖率另列，空分母记为不可计算。现有[追踪入口](../workloads/runner/run.py)限 C，`--trace-readers --first-wave` 限 Xarray 首波，`--trace-writers` 和 `--trace-branches` 需要 opt19-next guest。[来源和布局](../archive/COMMANDS.md#文件生命周期)能查根引用，无法覆盖所有真实读取。通用的 S/M/C 共读与同帧统计待补。逐页诊断另开批次，主表只用无追踪回放。

## 单轮选型

2026-12-25 的第一套六任务图含 Ruff、Django、Xarray、C4、SQLite 和 HF。使用 `wake`，每台 2 vCPU、8 GiB，原图零等待。只对部分图逐一测量 S 和 C，另在 SQLite BPO 测一次 M。SQLite BPO、C4 BPO 的 S 峰值分别为 2.51、4.58 GiB。Ruff TVCache 的 S、C 峰值为 9.58、9.74 GiB。筛选结果不能推断稳定收益。原始单轮表可用 `git show fc7d9fe3:improvements/workload-matrix/results/pairs.csv` 查看。

### 缓存与跨代实验设计复核

上批 9 份回执全部未触及整组内存上限。按图匹配第二个保存节点的 RETIRE 事件，读取 `exit_guest_capabilities.damon_delta_from_cold.bytes_reclaimed_regions`。S 在 SQLite BPO、C4 BPO、HF BPO、Ruff TVCache 分别为 0、0.66、2.11、694.24 MiB。这是 guest 自冷启动以来的累计回收量，不能归给某个文件或多个后继。详表与旧图口径见 `fc7d9fe3` 的 `improvements/hpdc27/results/ACCEPTANCE.md`。
