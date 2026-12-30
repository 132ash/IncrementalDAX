# 工作负载、采样和回放

[主实验](../test1-e2e/README.md) · [下一步](../test1-e2e/NEXT.md) · [采样与冻结](SAMPLING.md) · [TVCache 分叉规则](TVCACHE.md) · [无模型回放](REPLAY.md)

## 当前输入

[按任务与批次查轨迹、冻结图和受控树](trajectories/README.md) · [选题与测试](../test1-e2e/NEXT.md) · [结果与缺项](../test1-e2e/ACCEPTANCE.md)

| 目录 | 内容 |
| --- | --- |
| [trajectories/](trajectories/) | 采样顺序、真实工具、退出和反馈摘要。按任务与来源批次保存，上游等待和固定检查单列 |
| [graphs/rollout/](graphs/README.md) | 可回放三图、输入声明与审计清单，受控 TVCache 只保存相对自然图的差异和独立核验记录 |
| [tasks/](tasks/) · [common/](common/) · [runner/](runner/) | 任务协议与终验、公共采样和构图、VM 与回放执行 |
| [test1-e2e/](../test1-e2e/README.md) | 任务报告与脚本，按批次保存精简结果和验收。历史图集仍按[原入口](#历史图集与工程核验)核对 |

`evaluation/run.sh corpus verify` 核对仓内输入。`evaluation/run.sh corpus export c4 "$D"` 在新的仓库外绝对路径 `D` 恢复可核验的 C4 冻结包。Maven 的自然图、原实测组合与早晚分叉分别用 `maven`、`maven-prefix`、`maven-stages`。

## 开放式 rollout

**先用 BPO 确认任务是否适合测增量共享。** 在上游 A 观察模型真实的命令、修订与失败，按版本标记父代产物和实际读者。重点看多个后继是否继续使用同一份增量，在多次验证和局部改写后还有多少未变内容，以及恢复后还要执行多少步。保留短后缀、弱共读、重写和失败记录。参见[为什么从受控场景转向实采](../test1-e2e/README.md#为什么换成开放式采样)和[选题表](../test1-e2e/NEXT.md#3-用同一张表选题)。

三图按 **BPO → PaTR → TVCache** 复用同批同题的真实轨迹。由 Codex 通读轨迹、核对逐工具读写和后续工作，选择 BPO 切点、PaTR 比较边界与父代、TVCache 四路来源与分叉。自动识别器只提供参考。执行器按指定位置重建真实前缀，核对来源和反馈。采样与回放每台 VM 1 vCPU、4 GiB，每波最多四台，回放[不模拟模型等待](REPLAY.md#模型等待与单机规格)。

[新三图约束](../../improvements/current/SAMPLING_DESIGN.md)在 C4 通过 [逐次决定与续采](SAMPLING.md#c4-逐次决定与续采)接入。未指定 `--codex-design` 的三图批仍按 `shared-rollout-v1` 自动调度。其他候选任务要先接入指定位置续采，再按当前方法构图。下表中九次和七十二次是完整计划的计时次数，实际通过数见[批次进度](../test1-e2e/ACCEPTANCE.md#各批次到哪一步)。

| 选项 | 冻结范围 | 回放方式 |
| --- | --- | --- |
| `--pilot c4 --codex-design` | C4 三图，先采自然主干，按 `review` 和 `decide` 逐轮续采 | 三图全部核验后执行 9 次整图对照 |
| 旧自动调度 `--pilot c4` 或 `--pilot maven` | [C4](../test1-e2e/c4/README.md) 或 [Maven](../test1-e2e/maven/README.md) 单题 3 图 | 每图 S、D、I 各冷启动一次，共 9 次整图计时，省去页诊断和独跑后缀 |
| 旧自动调度，省略选项 | 另开八题全量批，24 图 | 同一协议，共 72 次计时 |
| [`--pilot c4-fork` 或 `--pilot maven-fork`](SAMPLING.md#单图工程验证) | 单切点 BPO 工程图，恢复两路 | [同图两次 S 回放](REPLAY.md#单图工程回放)，只验正确性 |

采样使用 [native-rollout-v2](SAMPLING.md#响应和动作怎样核验) 和 EPCC `deepseek-v4-flash`，开启思考、请求 `high`。仅宿主采样客户端持有密钥。见[持久 Bash 防护](SAMPLING.md#持久-bash-的边界)、[未执行决策的自动复核](SAMPLING.md#回执异常时怎样处理)和[反馈比较](REPLAY.md#反馈一致性)。[单路检查](SAMPLING.md#单路-maven-验证)不用于构图。

## IDAX 独立工程验证

[C4 分片诊断](../test1-e2e/c4/batches/ITKvs5XD/ACCEPTANCE.md)独立核对 cp 的 splice 返回、索引项转换与稳定物理帧。工程回执与正式成本分离，仓内复核沿用 `evaluation/run.sh e2e verify c4`。

[IDAX 默认配置](../setup/README.md#idax-默认配置)采用 2 秒合并版，`init BATCH` 的 C 路自动选用 indexed。独立 C4 用 [idax-prepare](REPLAY.md#idax-独立回放)。[两种报告间隔](../../improvements/dax-readahead/results/ACCEPTANCE.md#默认配置与回退)沿用尾页、整页和私有扫描样例。正式 S、D、I 对照保留原准入。

[共享读取机制验证](../../improvements/shared-reads/results/ACCEPTANCE.md)用 `evaluation/run.sh shared-reads BATCH LABEL` 和 `shared-reads-report` 在两台后继验证源与目标、预读、映射和首次修改。独立的 [C4 完整 BPO 复测](../test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md)单独核对无探针成本。原套件的构建、调度和结果不变。

[DAX 预读](../../improvements/dax-readahead/results/ACCEPTANCE.md)增加 `dax-readahead BATCH LABEL` 与 `dax-readahead-report CONTROL_RUN CANDIDATE_RUN`。两版共享同一个两路样例执行器。无探针复测使用 `evaluation/run.sh e2e BASE dax-readahead-prepare c4`，后续沿用 `shared-reads-run ORIGINAL_BATCH` 和 `shared-reads-report ORIGINAL_BATCH OUTPUT_DIR`。只允许指定的完整冻结 BPO、C 路径和独立登记。见[复算及实测范围](../test1-e2e/c4/batches/n8FhoSpj/ACCEPTANCE.md)。 读后回收版用 `dax-scan-prepare c4`，见[独立对照](../test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md)。两个机制复算命令可在末尾追加回收版的回执目录。

[分散写入诊断](../../improvements/dax-readahead/results/ANALYSIS.md#复查与复现)使用 `evaluation/run.sh dax-readahead BATCH LABEL --gaps` 和 `evaluation/run.sh dax-readahead-report CONTROL_RUN CANDIDATE_RUN --gaps`。这个参数选择单独的双分支样例，内核开关和原扫描样例保持不变。

[Linux 自动预读对照](../../improvements/dax-readahead/results/ACCEPTANCE.md#linux-自动预读对照)使用同一双分支输入，C4 只新增独立工程组 `evaluation/run.sh e2e BASE native-ra-prepare c4`，随后运行 `shared-reads-run ORIGINAL_BATCH`。复算 `shared-reads-report ORIGINAL_BATCH OUTPUT_DIR SHARED_BATCH DAX_RA_BATCH` 的末两项按顺序指定共享读取和 DAX 预读的历史回执，额外核对封存层与 RAM 驻留。原报告命令仍按原格式输出。

[共享尾页与减少重复查询](../../improvements/dax-readahead/results/ACCEPTANCE.md#共享尾页与减少重复查询)用 `evaluation/run.sh dax-readahead BATCH LABEL --tails` 运行双后继样例。用 `evaluation/run.sh dax-readahead-report CONTROL_RUN CANDIDATE_RUN --tails` 核验 native-ra 与 light-read，另按原命令核对扫描和整页样例。独立 C4 用 `evaluation/run.sh e2e BASE light-read-prepare c4`，沿用 `shared-reads-run ORIGINAL_BATCH`。复算加驻留表时用 `shared-reads-report ORIGINAL_BATCH OUTPUT_DIR SHARED_BATCH NATIVE_RA_BATCH`，顺序固定为关闭普通预读、恢复 Linux 自动预读。

[保存时报告空闲小块](../../improvements/dax-readahead/results/ACCEPTANCE.md#保存时报告空闲小块)用同一套 `--tails`、扫描和整页样例核验 light-read 与 free-report。独立 C4 用 `evaluation/run.sh e2e BASE free-report-prepare c4`。同一运行命令，复算用 `shared-reads-report ORIGINAL_BATCH OUTPUT_DIR NATIVE_RA_BATCH LIGHT_READ_BATCH`，附带每次保存的小块报告增量和 RAM 核对表。

## 公共实现

| 目录 | 职责 |
| --- | --- |
| [common/sampling](common/sampling/) | EPCC 客户端、全局并发限制、分支历史、策略、用量和采样回执 |
| [common/graphs](common/graphs/) | 登记、来源审计、四路选树、精确前缀合并和整批冻结 |
| [common/replay](common/replay/) | 反馈一致性、S/D/I 整图调度、成本核验和旧批复算 |
| [runner](runner/README.md) | VM 执行、父退出、保存与恢复、隔离和释放证据 |
| [inputs.py](inputs.py)、[common/contracts.py](common/contracts.py)、[isolation.py](isolation.py) | 固定镜像与输入、拼装题面和终验、隔离客户端与离线审计 |
| [tests](tests/) | 公共协议和回放回归。任务特有用例随各自目录维护 |

## 测试分工

从仓库根按改动选择一条命令。各组都离线执行，模型响应使用本地夹具。`test rollout` 已包含冒烟和规格检查。单个任务和公共协议的检查部分重叠，按实际风险补充遗漏的用例。

| 改动范围 | 命令 | 核对内容 |
| --- | --- | --- |
| 评测入口 | `evaluation/run.sh test` | 持久 shell、原生工具调用、工具中断、前缀树、登记、快照释放 |
| VM 规格 | `evaluation/run.sh test guest` | 登记与采样、回放读取同一输入，恢复时拒绝漂移，历史批只读 |
| 已发布输入 | `evaluation/run.sh corpus verify` | 采样顺序、自然图、受控树来源和回放清单，相关[回归](tests/graphs/test_corpus.py)随 `test rollout` 执行 |
| 公共 rollout | `evaluation/run.sh test rollout` | 同批复用与补采、四叶树、单轮调度、C4 工程分叉、冻结去除模型等待、拒绝重复派发、首差停查和清缓存边界 |
| C4 | `evaluation/run.sh test c4` | 三图和单图的采集与冻结、脚本切点、隔离和产物上限 |
| Maven | `evaluation/run.sh test maven` | 三图和单图的采集与冻结、交付、调度与受控前缀树 |
| 历史机制 | `evaluation/run.sh test history` | [归档](../archive/README.md#历史回归)和阶段目录保留的正确性、成本计量与页归因检查 |

复核已发布的数据用 `evaluation/run.sh e2e verify c4` 或 `evaluation/run.sh e2e verify maven`。前者保留 [C4 首差和未开始的组](../test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md)。明确需要全量检查时才用 `evaluation/run.sh test all`，它递归收集 evaluation 与 improvements。局部修改也可以直接指定下表中的单个文件或 pytest 用例。

~~~bash
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider --import-mode=importlib evaluation/workloads/tests/replay
~~~

| 范围 | 入口 |
| --- | --- |
| 客户端协议、队列、批次登记、停查与恢复 | [tests/sampling](tests/sampling/) |
| 三策略调度、来源审核、前缀合并和冻结 | [tests/graphs](tests/graphs/) |
| 反馈一致性、首差和资源释放 | [tests/replay](tests/replay/) |
| 构建选择、读写策略、[整批回放](tests/runner/test_suite.py)与计量 | [tests/runner](tests/runner/) |
| 多任务命令路由与图集选择 | [test_entrypoint.py](tests/test_entrypoint.py) |
| 单个任务的工具、产物和终验 | [Maven](tasks/maven/tests/) · [C4](tasks/c4/tests/) · [Django](tasks/django/tests/) · [Ruff](tasks/ruff/tests/) · [Xarray](tasks/xarray/tests/) |
| 历史受控图、旧采样器和 Codex 账本 | [归档回归](../archive/workloads/tests/) |

公共回执与轨迹模拟放在 [epcc_fixtures.py](tests/epcc_fixtures.py)、[fixtures.py](tests/fixtures.py) 和 [sampling/batch.py](tests/sampling/batch.py)，命令调用共用 [cli.py](tests/cli.py)。[四台 VM 的故障注入](tests/sampling/review_vm.py)需要单独制备，pytest 不会启动它。

## 任务目录

每个任务有独立目录，开放式任务用 `contract.py` 定义题面、产物和终验。新增任务时核对输入和协议摘要，任务特例在所属目录实现，再由公共接口登记，避免复制采样器和执行器。

| 任务 | 实例和检查 |
| --- | --- |
| [Maven](tasks/maven/README.md) | 离线编译 Log4j2，交付分级日志脚本 |
| [C4](tasks/c4/contract.py) | 压缩与原地解压，核对[分片状态](tasks/c4/frontier.py)、文件和内容 |
| [SQLite](tasks/sqlite/contract.py) | 数据库分析交付 |
| [HF](tasks/hf/contract.py) | 使用离线 DistilBERT 分类 |
| [Tokens](tasks/tokens/contract.py) | 在本地数据中检索指定内容 |
| [Retail](tasks/retail/contract.py) | 分析 DuckDB 数据 |
| [Django](tasks/django/contract.py)、[Xarray](tasks/xarray/contract.py) | 修复源码并交付能独立运行的回归检查 |
| [Ruff](tasks/ruff/) | 历史任务与镜像构建，不在八题登记范围内 |

## 历史图集与工程核验

- [旧版 Maven 三策略](SAMPLING.md#maven-三策略)保留 `maven-frontier-v1`、[多深度受控前缀](SAMPLING.md#从同批-tvcache-构造多深度受控前缀)、[早晚分叉八路树](SAMPLING.md#从准备到交付的八路分叉)和[JVM 与根盘附加核验](REPLAY.md#maven-三图回放的附加核对)。其他旧图见[历史图集](../archive/workloads/README.md)。
- 工程批核对 `stability.csv` 标出的[环境差异](REPLAY.md#工程批的环境差异)。旧版 Maven 可另行复核 [Log4j 调试时钟](REPLAY.md#log4j-调试时钟)和[编译警告换序](REPLAY.md#maven-编译警告)，保留原始失败。
