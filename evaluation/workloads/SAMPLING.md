# 开放式任务的交付接口与核验

[Maven 实例](../test1-e2e/maven/README.md) · [C4 实例](../test1-e2e/c4/README.md) · [在线登记](#登记和在线采样) · [离线构图](#离线核验与冻结) · [独立回放](REPLAY.md)

使用[既有的八份固定输入](inputs.py)。每题在对应镜像的原始工作目录启动。[题面与检查命令](common/contracts.py)只依赖任务名，兄弟分支使用同一份。交付接口约定最终如何调用程序或读取报告，工作过程中可直接用原输入、建索引或生成中间表示。模型看到本路及祖先的工具反馈。下表的检查样本及预期值不进入题面。

| 任务 | 交付要求 | 如何检查 |
| --- | --- | --- |
| [Maven](tasks/maven/contract.py) | 离线从 Log4j2 工程源码构建 API、Core。在工程根提供 `bash smoke.sh LEVEL ID`，用日志调用做参数替换。 | 检查脚本语法、INFO 42 仅输出一行、DEBUG b007 输出两行，核对逐字节内容、尾换行、退出码及空 stderr。 |
| [C4](tasks/c4/contract.py) | 在 `/app` 交付 `python3 compress.py INPUT OUTPUT` 与 `python3 decompress.py OUTPUT`，按原文件名与内容原地恢复。 | 枚举压缩目录，拒绝符号链接、非常规项、每级超过 30 项或任何文件超过 15 MiB。历史过程分用 33 个小文件，含空文件。终验用原始 9,898 个文件做一次往返，核对[整树摘要](tasks/c4/reference.py)。压缩输出放独立临时目录。 |
| [DistilBERT](tasks/hf/contract.py) | `/app/classify.py` 用本地 SST-2 权重离线完成 CPU 分类。标准输入为影评 JSON 数组，标准输出为同序整数标签。 | 一批五条，含两条结尾表明情感的影评和一条重复输入。严格区分布尔和整数。只验这批预测，资源约束在真实回放中检查。 |
| [Tokens](tasks/tokens/contract.py) | `/app/search.py` 按零起算的 Parquet 行号、UTF-8 字节偏移和长度读取参考答案片段，返回每条查询在全部回答中精确命中的行号升序去重表。 | 16 个固定查询，三次空结果，另含多行命中、异题命中与起始点落在多字节字符内部的情况。漏项、多项、重复与错序均扣分。 |
| [Retail](tasks/retail/contract.py) | 在 `/app/dbt_models_duckdb` 交付 `quality.json`。按 schema 和表名报告全部用户基础表行数及每列 SQL NULL 数。 | 核对 20 个 schema、803 张表、10,744 列、884,088 行和 955,479 个 NULL。还须匹配规范化报告摘要，以防总数相同但逐列结果错误。 |
| [SQLite](tasks/sqlite/contract.py) | 在 `/workspace` 交付 `python3 forecast.py` 和一次输出 `backtest.json`。用历史赛季与赛前信息预测 2015/2016 赛季的比赛胜平负。 | 独立查询源库按 ID 核对 3,326 场比赛的覆盖、次序和标签类型，重算正确场数并重跑 CLI 比对报告。评分衡量交付完整性，未设最低胜率。 |
| [Django](tasks/django/contract.py) | 在 `/testbed` 修复 #16819，保留工作树和 `regression.py`。 | 核验八项迁移行为，含正确抵消、模型及索引名大小写、无关操作、屏障和反序。运行提交的回归。 |
| [Xarray](tasks/xarray/contract.py) | 在 `/testbed` 修复 #6992，保留工作树和 `regression.py`。 | 核验六项坐标行为，覆盖简单索引、数据变量、辅助坐标、多层索引与部分删除。运行提交的回归。 |

各项布尔判据通过得一分，全部通过才记交付检查通过。未提交、脚本报错和部分通过均保留。检查器在子 shell 中切回原工作目录。新 PaTR 只在各代工具结束后对提交或剪枝路径终验，旧批过程检查另计。评分、交付摘要与终验都不会算入自主 TOOL。Django 和 Xarray 直接对当前工作树运行[已有行为用例](../archive/workloads/tasks/agent_code.py)，不从 HEAD 重写文件。

交付摘要只覆盖约定入口或报告。代码任务还包括相对 HEAD 的已跟踪 Python 差异。未纳入未跟踪的其他辅助文件或生成的二进制依赖。程序实际使用的库、权重、预测时有无偷看赛果、修复前是否真实复现，仍需结合原命令与反馈检查。举例来说，Maven 的脚本检查可以判别输出是否正确，无法独立证明该日志来自源码构建。交付检查也不能替代完整上游测试。

## 复核固定期望

校验器以离线输入摘要为前提。Tokens、Retail 的期望按以下方法在对应输入上重建，平时打分无需另行扫描全库。

- **Tokens** 的 [PROBES](tasks/tokens/contract.py) 仅保留查询坐标和行号。按文件顺序读取 1,000 行，对参考列 `ground_truth_solution` 先 UTF-8 编码再切片。逐行在 `(deepseek_reasoning + "\n" + deepseek_solution).encode()` 中按字节直接搜索，依次列出所有包含该片段的行号。
- **Retail** 用只读 DuckDB 枚举 `SELECT schema_name, table_name FROM duckdb_tables() WHERE NOT internal`。按原列名逐列计算 `count(*) - count(column)`。按 `report[schema][table] = {"rows": count, "nulls": {column: missing, ...}}` 汇总。对 `json.dumps(report, sort_keys=True).encode()` 求 SHA-256，须等于同文件的 `PROFILE`。
- 本次从本地 registry 校验镜像 manifest 与相关层摘要后，在宿主用临时提取的同一份 Parquet、DuckDB 与 SQLite 文件核对三题检查器。Tokens 的 16 个查询与逐行搜索一致，Retail 全量重算相符，SQLite 用全部预测主胜的测试样例重算得到 1,459 场正确。这些是检查器测试，不能当作模型采样或系统性能。临时数据与依赖已删除。

## 采样入口与范围

**采样要保留解题过程中的真实选择。** [早期受控任务](../test1-e2e/README.md#为什么换成开放式采样)预先限定了工具和分叉。现在固定输入、题面和终验，由采样模型自行决定命令和中间表示。Codex 根据真实读写和反馈选取完整工具边界，回放时不再做模型决策。

先查[已有采样和冻结输入](trajectories/README.md)。[下一步](../test1-e2e/NEXT.md)先根据 BPO 轨迹筛选工作负载，记录每个候选的取舍。筛选中止的批次保留缺项，不进入正式三组回放。

**新 rollout 批次从采样到回放统一使用每台 VM 1 vCPU、4096 MiB。** 适用于独立客户端检查、单图工程批、Maven 前缀验证、C4 与 Maven 三图和全量采样。规格随输入写入登记摘要，并与实际 VM 回执核对。历史 2 vCPU、8192 MiB 的登记只用于离线核账，不能续采，已有冻结图及结果保留原摘要。

[执行约束](../../improvements/current/SAMPLING_DESIGN.md#epcc-采样与离线构图) · [阶段验收](../../improvements/current/results/ACCEPTANCE.md) · [回放与复算](REPLAY.md)

**每题按 BPO → PaTR → TVCache 收齐 3/3，三图均由 Codex 读完真实来源轨迹后设计。** 八题全量为 24 图。每批只用自己的[登记](common/graphs/rollout_inventory.py)、输入与轨迹。具体步骤见 [C4 指引](../test1-e2e/NEXT.md)。

需要新决策时使用 [EPCC 客户端](common/sampling/flash.py)的 `deepseek-v4-flash`，显式开启思考并请求 `high`。不设 token、决策次数、工具次数、轨迹总时长或费用上限。单次 HTTP 请求超时 300 秒，单条工具命令超时 900 秒。服务自身的上下文、配额与限流仍然有效。

### 新三图共用轨迹

先收集自然主干。Codex 按[三图设计](../../improvements/current/SAMPLING_DESIGN.md)逐条检查 TOOL 的实际命令、退出状态、反馈、根盘读写、产生或失效的文件版本及剩余工作。每次续采前指定来源、父链、工具序号、精确前缀、选择理由和分支数。阶段识别器、任务专用探针和选树器可提供线索，不决定如何分叉。仅有设备读写量无法确认文件版本或共享。

每图最大波宽四路，操作和反馈来自上游 A 的真实 VM。按记录恢复同批真实快照，或从干净 A 逐步复验已完成的原前缀，在完整 TOOL 返回后保存。复验首差停查。模型只看到本路和祖先，不能看到来源轨迹后半段、兄弟输出和系统目标。跨图[复用](common/sampling/shared.py)仍须逐条核对父链和原始历史，在目标 VM 实际执行。

| 顺序 | 采集与冻结 |
| --- | --- |
| BPO | 主干完成并终验后，Codex 选择一至两个仍有实质后续工作的切点。重建并核对主干，两个切点各恢复两路，只有一点时恢复四路。主干另计。确无可复现位置才报告缺项 |
| PaTR | 每代四路，最多四代。Codex 结合来源轨迹指定比较边界，根据本代各路截至边界的进展、退出状态及编号决定唯一可继续的未提交父代，记录剪枝理由。无胜者提早结束，末代到提交。同一来源决策同代仅用一次。全代结束后再对提交及剪枝路径终验，不运行中间评分 |
| TVCache | Codex 从前两图完整提交中选取四路，确定[早中晚分叉](TVCACHE.md)和补采位置，只补缺口，至多四条。四路分别在干净 A 上无模型复验。保留自然图与派生关系，正式树按波宽 `1,1,1,4` 执行 |

PaTR 和 TVCache 记录 `donors`，各条复用记录用 `reuse` 绑定原路径、位置和反馈，只有新决策带 `inference`。不同父状态下即使下一命令相同也不能合流。无补采的 TVCache 只写本地零费用记录。补采全部留在账本和采样统计，未选中的路径不进回放。整图计时在每个系统各做一次，[不跑页级诊断及后缀](REPLAY.md#执行)。

### Maven 三策略

新 Maven 同样由 Codex 看完整轨迹，结合依赖解包、构建、运行与后续重读选点。原 [Maven 环境与日志约定](tasks/maven/settings.py)保留。**以下八路调度及两种受控派生仅用于理解历史回执**，新批不走 `prefix-check`、`prefix-deep` 或旧图单独计时。

历史 `maven-frontier-v1` 的登记和图摘要覆盖具体调度、提示、进程环境与捕获上限。

| 策略 | 如何调度和核对 |
| --- | --- |
| TVCache | 两路独立先行。每路固定分配一条短建议、两条长建议。连续可推荐的检查、准备和首次构建命令构成长前缀，短前缀止于最后一次成功准备，没有准备时至多建议首步。不可推荐时长度为零。后六路各自冷启，原始操作和反馈一旦不同，不再推荐。分配、实际采纳和最终折叠分别核验 |
| BPO | 主干至多保留三个严格推进阶段的候选点，每次恢复主干到下一段。提交后只展开还有后续自主工具的候选点，每点恢复两个后继。最后一个候选点若紧接提交仍保留其保存与释放证据 |
| PaTR | 每代四路，前三代分别在准备或更晚、构建或更晚、运行时暂停。以阶段、工具成功、较小路径编号依次择优。排除已提交者，只保存一个胜者，下一代从同一父状态恢复四路。第四代运行至提交。无候选时早停。代内不用 `SCORE`，全部自主操作完成后才对未展开路径做交付检查与终验，最后保存或退出 |

阶段按工具实际返回划分。准备识别工具链配置或解压等操作，构建区分非零和零退出，运行识别 Java 或 smoke.sh 调用。同一操作至多保存一次。复合命令可能掩盖构建子命令的失败，`build-ok` 仅说明工具整体返回零。需要结合实际构建日志、脚本和终验证据判断任务成功。剪枝、构建失败、未交付、零合并均计入原有分母。

### 从同批 TVCache 构造多深度受控前缀

原始 TVCache 从八个干净环境出发，首步不同可能得到八个根。受控变体 `maven-module-tree-v5` 只用于研究共享发生在不同深度时的系统开销。保留全部原始采样和费用。它不代表模型自然采用建议的比例，也不用于评价搜索策略优劣。

[前缀重建](tasks/maven/maven_prefix.py)只接受分支最初一段检查后紧接已知的 JDK 和 Maven 仓库解包，且首次构建有明确的模块列表。将这些初始检查替换为以下准备和检查。模块分组根据已经采完的命令确定，回放时没有在线选组。

1. 解包原 Maven 仓库，确认目录存在。八路都需要相同的仓库。
2. 按首次 `-pl` 选项逐项检查非空的项目文件。带 Java 9 模块的四模块组与只构建 API 和 Core 的双模块组在这里分开。
3. 按原安装路径及解包选项安装并检查 JDK。只有操作与原始反馈相同的路径可继续共用。保留原准备命令的其余部分，把已经执行的解包替换为就绪检查。持久 Bash 的行号随输入累计。新前缀较短时，在修改的准备命令开头保留被移除的源代码行数，按每次派发的两行包装和命令内换行计算，不增加任何命令。`git status --short` 可能刷新工作树索引。若原先包含它的检查被替换，仍在准备命令中执行它，原本在后缀的检查留在原处。之后全部构建、修复、失败、产物和终验须逐条复现。

历史流程要求先完成原始 3/3 的[核验和冻结](#离线核验与冻结)，保留只读镜像服务，`B` 指向原始采样批次目录。以下步骤无模型，复核已有回执只需 `evaluation/run.sh e2e "$B" prefix-export`。这两个入口也会从同批记录生成或核验 JVM 与空间核对记录。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
sudo -n mkdir -m700 "$B/prefix-check"
sudo -n evaluation/run.sh init "$B/prefix-check/upstream" --guest 1x4096
"${pin[@]}" evaluation/run.sh prepare "$B/prefix-check/upstream" A maven
evaluation/run.sh e2e "$B" prefix-run
~~~

[执行器](tasks/maven/prefix_check.py)分两波各四路在 A 新建八台独立 VM，每路完整执行，按原反馈规则逐项核对原准备尾部和后缀。首差停查。只有八路通过后才按本次真实操作与原始摘要[精确折叠](common/graphs/trie.py)。从根累计的自主工具数为分叉深度，每个分叉须有至少两个直接后继。构图要求至少三个不同深度。连续单链仍在同一台 VM 上执行。

[独立导出](tasks/maven/prefix_export.py)产生 `$B/controlled/`。原三图清单、Maven 输入、BPO 和 PaTR 逐字节保留。受控 TVCache 记录原始波次和原图摘要，原模型决策只与还原后的原图核账。新增 `audit/control.json` 绑定原清单、受控图、命令计划、八路回执、各分叉深度与实际操作数。系统端需要这个文件、`audit/manifest.csv` 和完整 `frozen/`。复现本次校准后的结果还须携带[两份附加核对记录](REPLAY.md#maven-三图回放的附加核对)。将[系统对照](REPLAY.md#执行)的批次目录指向 `$B/controlled`，三个系统使用同一份输入。

### 从准备到交付的八路分叉

新实验按 [TVCache 结构与深度规则](TVCACHE.md)选择输入。Maven 的 `maven-t4-stages-v2` 只接受原批 `tdBcsxQa` 的自然图摘要。分发包用于回放。重建还需要同批上游原始回执。用新私有目录进行派生，保留原三图和此前的 v5 结果。下面的 `B` 为采样原件目录，`D` 为新目录。准备本地只读镜像服务和 A 安装后，在仓库根运行。

~~~bash
set -euo pipefail
umask 077
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
D=$(mktemp -d /data/idax-maven-stages-XXXXXXXX)
sudo -n cp -a "$B"/{flash,flash-registration.json,upstream,frozen,audit} "$D/"
evaluation/run.sh rollout "$D" audit "$D/rechecked"
sudo -n cmp "$D/audit/manifest.csv" "$D/rechecked/manifest.csv"
setfacl -m u:root:--x "$D"
sudo -n mkdir -m700 "$D/prefix-check"
sudo -n evaluation/run.sh init "$D/prefix-check/upstream" --guest 1x4096
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 \
    evaluation/run.sh prepare "$D/prefix-check/upstream" A maven
evaluation/run.sh e2e "$D" prefix-deep
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.graphs.tvcache_shape \
    "$D/frozen/maven-rollout-tvcache.json" "$D/controlled/frozen/maven-rollout-tvcache.json"
~~~

按 [deep.py](tasks/maven/deep.py) 取原始 t4 并沿用 v5 的准备变换。以变换后完整 t4 的 32 条 TOOL 为编号基准。在保留全部非零退出、构建、最终脚本和终验的前提下，分别保留或跳过第 5 条 POM 摘要检查、第 21 条编译检查和第 31 条 Java 原型试跑。省略操作时在下一条命令前保留其源代码和派发占用的行数，避免改变 Bash 错误行号。没有新增空 TOOL。八路编号只标识派生选择，原有模型路径及费用仍按原图计算。

两波共八台全新 A 逐步核验兼容性，单机 1 vCPU、4096 MiB。旧采样规格仍记在原图。以本次完整 t4 的实际操作及原始反馈摘要为共同祖先，各派生路径沿用该路的对应步骤。每路的独立实跑回执用来验证投影。使用现有比较规则核验 Maven 耗时等变化，禁止把归一化结果作为前缀键。导出后先核对深分叉和两种实际后继，再按[单图对照](REPLAY.md#单独比较-maven-tvcache)运行。系统批完成并释放运行资源后用 `setfacl -b "$D"` 撤销本次临时权限。

### 单图工程验证

采样和回放先选一种任务，每批仅登记一张单切点 BPO 图。父 VM 在保存后退出。两个后继独立恢复，分别工作到提交。没有保存、缺少后继工具或未完成终验的图无法通过工程验收。冻结图登记了批次、题目和范围，正式对照拒绝工程图。

| 登记选项 | 主干在何时保存 | 还要检查的证据 |
| --- | --- | --- |
| `--pilot c4-fork` | 操作结束时首次发现 `/app/compress.py` 或 `/app/decompress.py` 是非空普通文件 | VM 每条工具返回文件状态，排除软链接和空文件。复核脚本继承、两路后续工作和真实语料往返 |
| `--pilot maven-fork` | 首次匹配 Maven 构建或 Java 源码编译的命令返回后 | 结合实际构建输出、父代遗留状态和两路后继操作判断切点是否有效 |

两种工程批与三策略批共用[决策协议](#响应和动作怎样核验)和[回放规则](REPLAY.md#反馈一致性)。以下用 C4 举例，换题时将 `task` 改为 `maven`。

在仓库根执行。环境和只读镜像仓库见[采样器验证](#独立验证采样器)。为避免其他工具继承凭据，只有探测和采样使用含密钥的环境。失败后保留本批证据并检查释放情况。

~~~bash
set -euo pipefail
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
task=c4
B=$(mktemp -d "/data/idax-$task-fork-XXXXXXXX")
(unset EPCC_API_KEY && evaluation/run.sh rollout "$B" register --pilot "$task-fork")
evaluation/run.sh rollout "$B" probe
(
    unset EPCC_API_KEY
    setfacl -m u:root:--x "$B"
    sudo -n evaluation/run.sh init "$B/upstream" --guest 1x4096
)
evaluation/run.sh rollout "$B" sample
unset EPCC_API_KEY
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
evaluation/run.sh rollout "$B" audit "$B/recomputed"
sudo -n cmp "$B/audit/manifest.csv" "$B/recomputed/manifest.csv"
~~~

核验 1/1 后先查看[环境差异](REPLAY.md#工程批的环境差异)，再执行[双次工程回放](REPLAY.md#单图工程回放)。表中保留退出非零的工具，脚本交付和终验单独核对。

### 响应和动作怎样核验

新批登记 `native-rollout-v2`。探测、实际采样、离线核验共用[原生调用定义](common/sampling/flash.py)。每次将题面、本路和祖先历史、可用建议及反馈要求作为一次请求交给模型。每个响应必须正常结束于 `tool_calls`，且只有一个 `shell_decision`，没有附带正文。型号、参数和用量均需核对。推理正文不进入历史。推理用量和强度回显缺失时留空，不因此重发。

- 参数只有 `action` 和 `command`。`inspect`、`prepare`、`attempt` 必须带完整命令。提交 `submit` 和采纳建议 `adopt` 的命令为 JSON null。只在当前有建议时接受采纳。
- 反馈提示、持久 shell 策略和回放规则随批登记。模型在 VM 内保存长日志，展示关键错误、稳定的计数和真实退出状态。探测只核对 `inspect` 和 `pwd`，不执行。
- 旧 Flash 批次只按原登记离线核账。正文、旧原生和当前原生协议的样本不能混用。新批无法切换到旧协议。

### 持久 Bash 的边界

新登记的批次和独立验证使用 `bash-subshell-v1`。模型仍给出原始命令。普通命令在同一个 Bash 中执行。命令含显式 `exit`、替换进程的 `exec` 或 `set -e/-u` 时，[执行器](runner/vm/guest_shell.py)会尽量识别并在子 shell 中执行整条命令一次。它继承当前状态并返回真实退出码，文件写入保留，子 shell 中修改的目录、变量和导出不会影响下一条命令。持久环境应单独设置。该识别只覆盖常见写法，不能保护动态拼出的命令或外部信号。

`subshell` 随 TOOL 反馈进入摘要，采集与回放按同一登记选择执行方式。若会话仍丢失，私有中断记录保留可取得的派发信息，禁止凭退出信号补写反馈或重新执行。旧登记沿用原执行方式。

### 独立验证采样器

**以下检查独立于试点。** [已完成的工作](../../improvements/current/results/ACCEPTANCE.md#旧版采样器工作记录)列明三批封存目录和最近一次失败原因。用下列命令可以在本机复核两个独立验证，均不请求模型或重新启动 VM。第二条使用已经存在的故障测试目录，先确认原回执可读。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
V=/data/idax-client-m9hin5y1
R=/data/idax-review-teDvpdFf
evaluation/run.sh rollout "$V" client-report
sudo -n test -s "$R/check/trajectory.json"
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.tests.sampling.review_vm "$R"
~~~

[真实客户端验证](common/sampling/client_check.py)使用独立任务和四个持久 shell。[这次交互](../../improvements/rollouts/results/flash/schema-client.json)发生在取消思考证据要求前，保留当时的两次停查。历史正文协议的[故障测试](tests/sampling/review_vm.py)使用真实 VM 和模拟回执，标记为 `review-fixture`，覆盖不报告推理用量和报告 0 两种情况。两种输出均不能进入正式轨迹或回放。仅在请求格式或客户端条件改变、既有证据不再适用时重新验证。先用 `evaluation/run.sh test` 做本地回归。

在仓库根目录使用独立的可写卷。宿主需要免交互 sudo、bubblewrap、NUMA 0、CPU 8 至 54 的偶数核、KVM、ublk、上游 A 构建和[本地镜像仓库](../setup/README.md)。确认只读 registry 可达、镜像摘要匹配，运行层与制备缓存支持硬链接。若从已有数据启动临时 registry，使用独立容器名、只读数据挂载，配置 `storage.maintenance.readonly.enabled=true` 和 `storage.maintenance.uploadpurging.enabled=false`，仅供本机使用。用后仅释放本次创建的资源。

以下为需要新验证时的入口。通过宿主环境提供 `EPCC_API_KEY`，不在命令或文件中写入值。制备和离线工具不接收密钥。验证命令自动发起同协议探测。若另行复用，须先核验探测的原生请求和配置一致。

~~~bash
set -eu
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
V=$(mktemp -d /data/idax-client-XXXXXXXX)
setfacl -m u:root:--x "$V"
(
    unset EPCC_API_KEY
    sudo -n evaluation/run.sh init "$V/upstream" --guest 1x4096
    numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh prepare "$V/upstream" A maven
)
evaluation/run.sh rollout "$V" client-check
unset EPCC_API_KEY
evaluation/run.sh rollout "$V" client-report
setfacl -b "$V"
~~~

仅在复测历史正文协议的人工恢复机制时，另建空目录 `R` 并用同样方式初始化和制备上游 A。移除所有模型凭据，只在交互终端运行 `sudo -n /usr/bin/python3 -EB -m evaluation.workloads.tests.sampling.review_vm "$R"`。核实四路先各执行了一条命令、四个异常编号均属于本次注入、没有未结请求，再按终端提示输入本次编号。该测试会校验 shell 变量、磁盘写入次数和错误命令未执行，自动核对引用并清理运行层与制备副本。已有回执时同一命令只复算。结束后撤销本次添加的目录 ACL。

### 单路 Maven 验证

`maven-check` 在独立目录中只启动一台上游 A，使用[主实验 Maven 题面和交付检查](tasks/maven/contract.py)。它从无父分支、无建议的持久 shell 开始，运行到显式提交，保留逐轮原始反馈。每条命令与主实验一样有 900 秒超时。回执标记为 `rollout-check`，不能加入单题试点或八题全量，不能构图或回放。

复算[已完成的单路样本](../../improvements/rollouts/results/ACCEPTANCE.md#单路-maven-验证)只需以下命令。报告与[脱敏结果](../../improvements/rollouts/results/flash/maven-check.json)应当一致。

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh rollout /data/idax-maven-check-4EBVOR1M client-report
~~~

仅在需要新样本时执行以下步骤。先启动本机只读镜像服务。

~~~bash
set -eu
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
M=$(mktemp -d /data/idax-maven-check-XXXXXXXX)
(
    unset EPCC_API_KEY
    setfacl -m u:root:--x "$M"
    sudo -n evaluation/run.sh init "$M/upstream" --guest 1x4096
    numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh prepare "$M/upstream" A maven
)
numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh rollout "$M" maven-check
unset EPCC_API_KEY
setfacl -b "$M"
evaluation/run.sh rollout "$M" client-report
~~~

报告的 `verified` 只统计通过提交、产物和四项交付检查的路径。过程验收还要在仓外核对源码编译、脚本实际使用的类路径和运行结果。`observations` 按自主 TOOL 从 1 起编号，分别列出 shell 非零退出、Maven 构建成败标志、构建时钟、应用日志时间戳和带日期的文件清单。后续正式 Flash 的 Maven 路径表也按同一方法记录。复合命令最后一个程序返回 0 仍可能显示构建失败，日志摘录也可能来自早先的尝试。核查时保留全部命令、时间字段和失败。单路验证始终标记 `replay_checked=false`。只有对应批次冻结后的实际回放才能验收该批反馈的可复现性。

### 登记和在线采样

**C4 单题三图显式使用 `--pilot c4 --codex-design`。** [登记](common/graphs/rollout_inventory.py)固定 `codex-design-v1`、资源、模型、任务、反馈策略、分叉预算和诊断提示。旧 `--pilot c4`、Maven 和八题全量仍是自动调度 `shared-rollout-v1`，只用于原流程。两种登记不能互换。

~~~bash
set -eu
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
B=$(unset EPCC_API_KEY && mktemp -d /data/idax-c4-three-XXXXXXXX)
printf '%s\n' "$B"
(unset EPCC_API_KEY && evaluation/run.sh rollout "$B" register --pilot c4 --codex-design)
evaluation/run.sh rollout "$B" probe
(
    trap 'unset EPCC_API_KEY; setfacl -b "$B"' EXIT
    (unset EPCC_API_KEY && setfacl -m u:root:--x "$B" &&
        sudo -n evaluation/run.sh init "$B/upstream" --guest 1x4096)
    evaluation/run.sh rollout "$B" sample
)
unset EPCC_API_KEY
~~~

每个新批次有独立的 `batch_id`。试点通过 `scope` 选择题目，省略选项时按全量登记。登记整表摘要写入每份轨迹和冻结图，防止换序、跨批或事后缩减范围。主机只为 ublk 服务临时增加 root 穿越权限。上游 A 每台 1 vCPU、4 GiB，AgentENV 与 guest 在独立网络命名空间中，只中继本地镜像仓库。

### C4 逐次决定与续采

`sample` 在每个决定前输出 `Review`、位置和摘要，保留当前会话。另在无凭据终端将 `B` 设为同一私有目录。查看当前请求、`upstream/sample/<图名>/dispatch.jsonl`、`feedback.jsonl` 和已完成的来源轨迹。将工具与 `io` 按事件号配对。根盘扇区数乘 512 得到字节。原始派发、反馈和判断记录在私有目录核对。[公开采样序列](trajectories/README.md)保留已核验的命令和反馈摘要，排除终端输出。

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh rollout "$B" review
evaluation/run.sh rollout "$B" decide < "$B/decision.json"
~~~

每次用新决定回答当前请求。JSON 对象写入请求的 `review` 摘要和 `why`，说明截至该步的产物、实际读写、剩余工作、取舍、缺口和路数。按下表添加字段。命令和反馈始终取自原轨迹。不得在回答中向 VM 下发命令。无法继续时提交 `stop` 为真并说明原因，保留中断现场及分母。

| 位置 | 追加字段及含义 |
| --- | --- |
| `cuts` | `cuts` 为自然主干上一个或两个递增的完整 TOOL 序号，从 1 起算。切点后至少有一次 TOOL。主干先独立跑完并终验，再用干净 A 严格核对原始反馈，按序保存、退出父 VM 和恢复。主干重建及四路后继进入系统图。首次发现用的 `natural` 在冻结包中只供追溯，单独计入采样 |
| `gN-boundary` | `until` 为本代各路的累计比较深度，含真实祖先。前三代逐次指定大于父代深度的整数，末代填 `null` 到提交。提前提交即停止该路 |
| `gN-winner` | `progress`、`reasons` 为分支名到进展等级、逐路依据的映射。仅使用本代截至边界的操作和反馈。可继续者填非负整数，高者优先，平手按本步成功、编号较小排序。提交或不可继续者填 `null`。显式给出 `winner` 分支名，无胜者或末代填 `null`。核对后才终验和剪枝 |
| `tN` 缺口 | `source` 为候选全名，`depth` 为原始前缀工具数，`reason` 为 `early`、`middle` 或 `deep`。无可用来源时才从根补一条，三项分别为 `null`、0 和 `root`。每前缀一次，最多四次。每次复读后再决定 |
| `tN` 定稿 | `sources` 按早分出、中分出、晚分出两路的顺序列四个完整来源。`cuts` 填三个累计深度，`first_pack` 和 `packed` 分别填首次全量尝试和仍可继承的成功打包序号，`successors` 写两项晚分叉求解依据。严格折叠原始操作和反馈，在四台干净 A 上逐路复验 |

[决定与核验](common/sampling/design.py)在每图私有目录下保留 `design/*.request` 和对应 `.json`。摘要绑定批次、来源摘要、父链和工具边界。人工判断负责说明文件语义。程序重算指定的拓扑、资格、并列次序、同代复用、路径展开和精确前缀。分片元数据 `observed` 只统计登记的 `/app/shards` 在工具返回时可见的合规布局。代号在该祖先内有效，跨独立 VM 的同号不代表同一文件。没有观测时需另据真实工具和反馈判断。

### 回执异常时怎样处理

1. 一次只采一图，全部分支和重试共享最多四个在途请求。服务暂时不可用时退避，限流时暂停队列。同一决策含首发最多五次。
2. 可复核的动作格式错误触发 `unexecuted-action-v1`。排空在途请求，核对请求摘要、账本及未执行状态，保留已接受的兄弟决策，只在原会话自动重发被拒的请求。最小探测异常直接停查。
3. 鉴权、额度、模型或参数冲突、截断、用量异常及次数耗尽均停止采样。已派发操作与反馈逐项配对，包括评分、产物及终验。缺少反馈时保留中断证据，不能在新 VM 中重发。命令非零退出有真实反馈，模型可以据此继续修改。
4. 私有 `dispatch.jsonl` 在每次 RPC 前写入事件号与操作，`feedback.jsonl` 按完成顺序记录。核账时用事件号、分支和命令配对。失败、未知费用与清理结果分列，见[阶段验收](../../improvements/current/results/ACCEPTANCE.md)。

[调度器](common/sampling/rollout.py)向模型展示本路和祖先的命令及实际反馈。单次反馈可见 12,288 字节，超长时保留首尾并标记截断。让模型自行复现、实现、排错和验证，保留零工具提交、失败和退化图。每条命令只在对应 VM 的持久 shell 中执行，思考原文不进入历史。

按[三图登记顺序](#新三图共用轨迹)核对每次复用与新决策。已确认的补采全部保留。用尽四次仍无法形成合格的 TVCache 树时停止，不能靠只跳步或拼接路径凑足四路。

原始轨迹写入 `upstream/sample/<图名>/trajectory.json`，同图的失败和重试共用 `upstream/costs/` 下的账本。每题完成三种策略后，核对引用和清理回执，释放本题的一次性运行层和制备副本。中断时先核实服务、VM、快照、挂载、映射和打开文件已释放，再归档失败。只在原登记和原账本下继续未执行项。已经派发工具时不得从头重采。见[Maven 试点中断](../../improvements/current/results/ACCEPTANCE.md)。后续工具调用抛出异常时，`partial.json` 的未完成路径用 `interrupted` 私下保存命令、事件号、标准输入、超时和可得的 shell 诊断。事件行只记其摘要。核账检查原决策与派发记录的一致性，缺少反馈的命令不补退出状态。

### 离线核验与冻结

新批离线时核对 Codex 的三图记录和实际派发、保存、恢复、父退出、剪枝、补采及终验。按指定拓扑复算，不能让原自动规则重新选点或另选路径。所有模型补采须在离线前完成。保留自然图，必要时从同批已采路径无模型复验并独立冻结受控 TVCache 树，按来源分别记账。

**离线核对与登记的调度相同。** 试点和全量共用以下命令。在线队列清空且进程退出后执行。两条入口均隔离网络、主目录和模型凭据。缺项时可单独运行 `audit`，输出目录必须是批次下尚不存在的直接子目录。缺项会返回非零并列出登记的全部项目。发现越界输入时，`unexpected.csv` 按来源列出数量。冻结预检失败时生成 `gaps-*/`，不得作为回放清单。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
out="$B/recomputed-$(date +%s%N)"
evaluation/run.sh rollout "$B" audit "$out"
sudo -n cmp "$B/audit/manifest.csv" "$out/manifest.csv"
~~~

[核账](common/graphs/sampling.py)先验证全部原始轨迹、VM、请求摘要和配置、队列、用量、工具反馈、评分、终验及清理回执。随后[离线构图](common/graphs/portable.py)，还原 BPO 和 PaTR 的实际父链，按完整操作及反馈精确折叠 TVCache，复核展开和重折叠。去除模型等待。只有整批通过并独立复算一致才使用 `frozen/` 和 `audit/manifest.csv` 进入[对应范围的回放](REPLAY.md)。

- `stability.csv` 列出可能受执行环境影响的操作、原规则和待查项目。没有命中时省略。复核方法见[反馈一致性](REPLAY.md#反馈一致性)。
- `probe.csv` 单列探测。`manifest.csv` 列出身份、摘要、用量和资格。推理 token 属于输出，缓存命中属于输入。费用采用核验目录中的最高时段倍率估算。无有效回执的调用单列未知，不按零费用结算。
- `sampled_paths.csv` 记录未冻结片段。异常分别写入 `queue_errors.csv`、`failures.csv` 和 `failed_paths.csv`，区分已派发、已反馈、已提交和已终验。
- 新批清单的 `decisions` 包括复用。用 `reused` 核对复用数，用 `provider_receipts` 核对实际推理回执。TVCache 的 `supplements`、`supplement_tools` 分别记录额外路径和工具数，计入采样分母。
- `sampling.csv`、`paths.csv`、`prefixes.csv` 分别按图、片段与切点统计。按题检查真实工具、失败后修订、交付物和终验。结合原始记录核对源码构建及修复前后回归，缺证据处保留未知。祖先累计数不可跨片段求和。
