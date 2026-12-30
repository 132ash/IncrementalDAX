# 开放式 rollout 的三组离线回放

[执行约束](../../improvements/current/ADJUSTMENTS.md) · [采样与输入核账](SAMPLING.md#采样入口与范围) · [阶段验收](../../improvements/current/results/ACCEPTANCE.md) · [清除版构建](../setup/README.md#每次保存清除-guest-普通文件缓存) · [逐页诊断口径](../checkpoint/rollout/OBSERVATIONS.md)

**正式三图由 Codex 按[同批真实轨迹](../../improvements/current/SAMPLING_DESIGN.md)设计并在计时前锁定。** 单题按 BPO → PaTR → TVCache 的顺序，每图 S、D、I 各冷启动一次，共 9 次。现有 `shared-rollout-v1` 冻结包仍按原登记复算。当前命令见[正式系统对照](#正式系统对照)和[执行](#执行)。

[仓内冻结输入](trajectories/README.md#离线核验和导出)可先通过 `evaluation/run.sh corpus verify` 检查。用 `evaluation/run.sh corpus export c4 "$D"` 导出至尚不存在的仓库外绝对路径，再按对应范围制备。Maven 的原三策略实测组合用 `maven-prefix`，早晚分叉只测 TVCache 的组合用 `maven-stages`。导出保留原审核结果，不改变构建与回放准入。

## 先选对回放入口

系统比较只改变已登记的系统和开关。各组从冷态执行同一套命令，独立创建检查点和恢复分支，验证同样的反馈及终验。用 [I 对 S](../test1-e2e/README.md#怎样判断-idax-的优势)衡量在 TrEnv-X 同栈代理已有的基底共享与父 RAM 继承之上还能节省多少内存，再用 I 对 D 检查清缓存对照下的收益和重读代价。

| 目的 | 入口与结果 |
| --- | --- |
| 复核公开数据 | `evaluation/run.sh corpus verify` 核对图。`evaluation/run.sh e2e verify c4` 核对已发布回执表和未通过项。两条命令都不启动 VM |
| 复现原协议 | [`prepare c4` 与 `run`](#执行)锁定 `standard-kvm-clear`，原 S、D、I 同版。各图只测一次，遇首差停止 |
| 验证当前默认版 | [`idax-prepare c4`](#idax-独立回放)读取完整三图审计，仅对指定 BPO 跑一次 I。对照取历史批，按[版本与轮次](../test1-e2e/ACCEPTANCE.md#当前默认-idax-的-c4-bpo-结果)选行 |
| 核对历史 Maven | [两轮调度与附加核验](#历史批次的对照与复算)按原登记复算。自然 TVCache 和两棵受控树使用不同摘要 |

## 模型等待与单机规格

本阶段的 rollout 回放不重现模型请求、重试或排队耗时。[冻结导出](common/graphs/portable.py)移除模型等待事件，[执行器](runner/run.py)要求 `--wait zero`。工具命令、工具自身的等待、VM 启停、保存恢复和分支同步仍然实际执行。历史其他类型的图可以有不同的等待策略。

新采样、单图工程回放和正式回放均为每台 VM 1 vCPU、4096 MiB。正式组上限仍为 12 GiB，无交换。历史单图的 2 vCPU、8192 MiB 回执仅按原配置核验。旧图在新规格上重新执行时另开运行批次，保留原输入和首差，不能沿用旧回放结论。

## 反馈一致性

新批在登记时固定 [tool-feedback-v1](common/replay/replay.py) 的规则、正则摘要和捕获上限。回放不调用模型。同一图离线核验和实际执行共用比较器。

| 记录 | 比较方式 |
| --- | --- |
| 原始反馈 `expected` | 按图逐条执行原命令，核对退出状态、信号、工作目录和 Bash 开关摘要、子 shell 标志、标准输出与错误、截断标志。原协议 C4 三图批还核对每个 TOOL 返回的分片和恢复状态 `c4_frontier`，单图工程批核对 `c4_scripts`。TVCache 只按完整操作和原始摘要折叠 |
| 长输出与解码损失 | 新批 Maven 每条流最多捕获 524,288 字节，其余任务为 24,576 字节。历史批沿用原登记。发生截断或出现替代字符时，VM 还返回总长度及全流 SHA-256，按原始字节摘要严格核对。模型单次可见上限另为 12,288 字节 |
| 自主 `TOOL` | 仅为命中规则的完整流另存 `replay_expected` 与 `replay_rules`。通用规则识别长文件清单日期、测试汇总耗时、三行 Bash 计时和 pytest 的实例标识。保留测试数量、结果、路径、文件大小和同一流内的对象引用关系 |
| Maven 工具 | 额外识别 Maven 汇总、Log4j 时钟、指定调试行中已知类型的对象编号，以及同源文件同检查器的相邻完整编译警告换序。保留 grep 行号序列、位置、正文和重复次数 |
| `SCORE`、`ARTIFACT`、`VERIFY` | 始终使用原始摘要，评分、产物和终验不应用工具规则 |

持久 Bash 启动时固定 `RES_OPTIONS=attempts:0`，避免外网关闭后 DNS 缓存改变工具报错。采样和回放分别保留实际反馈。完成时复核原始和比较摘要。首次反馈不符立即停查，私有 `first-divergence.json` 按实际完成次序记录图、路径、操作号、错误类别和预期及实测摘要。缺失响应时从失败事件和私有日志核对派发状态。不要修改图或替换命令。

Maven 任务的三张图绑定日志格式 `maven-log-view-v1`。采样时发现三种排版。对 `grep -n` 的完整 `[INFO]` 汇总行，保留十进制行号和匹配行的冒号或上下文行的连字符。对 `exit=数字 stdout=…| stderr=` 的单行记录，仅在出错流为空且有结尾分隔符时，逐段解析以竖线替换换行的日志。对行首的 `stdout=` 和 `stderr=` 及其 `INFO_`、`DEBUG_` 变体，保留标签，单独解析其后的日志消息。三种格式都用采样登记里的消息正则，编号、分隔符、标签、正文、状态和顺序仍须匹配。图内的 `presentation` 和清单的 `presentation_digest` 固定格式，`stability.csv` 单列 `numbered-info`、`pipe-log` 和 `stream-label`。该规则沿用原始摘要、前缀合并及任务终验。

[Maven 三策略](SAMPLING.md#maven-三策略)采样和回放都在每个冷启动的 guest 内设定并读回进程与待处理信号上限 8192，设置 `MAVEN_OPTS="-XX:ActiveProcessorCount=1 -XX:+UseSerialGC -Xmx1024m"`、`SOURCE_DATE_EPOCH=1704067200` 和 `PYTHONHASHSEED=0`，后继继承真实状态。启动回执核对上限和环境配置摘要。模型仍可按题意配置 shell，真实命令和结果均需复现。旧批曾因采样与回放的 VM 规格不同而出现反馈分歧。新批固定相同规格，仍需检查资源读数、系统版本及不稳定日志。

### 工程批的环境差异

先查看 `audit/stability.csv`。新冻结或独立核账检测到相关操作时才生成此表。表中用路径和操作号标记已登记的规则及可能引起差异的 VM 文件、进程上限、测速、截断或二进制输出。表中的 `exact` 仍要求原始摘要匹配。未知格式仍可能在真实回放时停查。

两个显式入口只能从一张已核验的原始工程图独立导出。保留原图和所有失败。导出程序重新核验完整上游回执，并检查移除附加比较和环境配置后能复算出原图摘要。重复执行仅复核。后一入口一次检查下面的全部差异，适合在工程回放前运行。正式三策略和全量批不接受这两个工程入口导出的图。

| 仓库根目录命令 | 另行核验的内容 |
| --- | --- |
| `evaluation/run.sh rollout "$B" guest-files` | 仅核对根目录清单中的隔离探针和服务文件，输出 `guest-files-v1/` |
| `evaluation/run.sh rollout "$B" tool-diagnostics` | 除上述清单外，核对压缩测速和含非 UTF-8 文件名的清单。输出 `tool-diagnostics-v2/`。需要恢复进程上限时输出 `tool-diagnostics-v2-env/` |

- **VM 清单。** 用事件的组、分支和 VM 编号找到启动或恢复记录，匹配继承的隔离探针。A 的 `/run/agentenv-runsv.pid` 和 S 的 `/run/idax-helper.log` 各自必须与实际后端相符，缺失、重复、换序和相邻行变化都失败。
- **吞吐率。** 只识别使用单调时钟的两种完整压缩诊断行。比较时排除 MB/s 字段，保留算法、级别、输出字节数、压缩率、正确性和行序。速度不作为系统性能数据。
- **文件名字节。** 只处理未截断、可由记录中唯一明确的字节字面量重建的文件名。原始流和回放流分别核对完整字节长度和 SHA-256，再比较长列表日期以外的全部字节。截断、歧义、摘要错误均不放行。
- **启动环境。** 主干实际执行 `ulimit -a` 且信号和进程数上限相同时，可随派生图记录该值。S 在 VM 内启动持久 Bash 前设置并读回两个真实上限。宿主不变，回放中的上限输出仍逐字节核对。

## 单图工程回放

[工程批](SAMPLING.md#单图工程验证)只验证真实分叉的可重复性。使用单图的 `audit/manifest.csv` 和 `frozen/`，固定 S、无探针、无模型，分别创建两个运行目录。工程批和正式套件统一按 1 vCPU、4 GiB 执行。命令假定 `B` 是仓外私有批次目录，本地只读镜像服务可用。C4 取 `task=c4`，Maven 取 `task=maven`。保留两轮原始回执，首差即停。分发包可直接解压到新的私有目录并令 `B` 指向该目录。原始采样主机如使用派生图，则将 `B` 指向上节对应的独立导出目录。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
task=c4
G="$B/frozen/$task-rollout-bpo.json"
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
sudo -n evaluation/run.sh init "$B/seed" --guest 1x4096 --standard-clear buffered --guest-expedited
"${pin[@]}" evaluation/run.sh prepare "$B/seed" S "$task"
for n in 1 2; do
    sudo -n evaluation/run.sh repeat "$B/seed" "$B/check$n"
    "${pin[@]}" evaluation/run.sh replay "$B/check$n" "$G" S --wait zero --cap 12
done
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.replay.verify_fork "$B"
~~~

[复核程序](common/replay/verify_fork.py)逐项检查反馈、交付、父退出、私写隔离、刷盘和资源释放，要求两次独立运行共用同一图、构建和镜像后备。重复核验已有回执只运行最后一行。若需再次执行图，用同卷的新目录代替 `seed` 和两个 `check` 目录，并把新运行目录作为复核程序的最后两个参数。完成后核对本批服务、映射、硬链接和打开文件，再移除本批临时运行层、制备副本和本次增加的 ACL。

### Log4j 调试时钟

本节和下节只用于复核旧版 Maven 工程图。新协议拒绝套用这两个历史扩展。

工程图的原规则未覆盖带行号、线程池名称的 Log4j 时间戳，以及插件加载耗时。限定格式的 [log4j-clocks-v1](common/replay/replay.py) 额外识别这三个位置。行号、线程名、级别、插件数、类加载器标识、报错内容和行序仍须匹配。截断流不应用该扩展。保留原规则下的首差，不能将扩展后的结果算作原规则通过。

在原批目录执行 `evaluation/run.sh rollout "$B" log4j`。程序在离线环境复核原清单与全部原始记录，从同一份完整轨迹生成独立的 `$B/log4j/{frozen,audit}`。新图绑定原图摘要及比较规则，仍限工程验证。再执行同一命令只复核。回放主机仅需新目录中的清单、输入和图。

### Maven 编译警告

若发现相邻的编译警告仅顺序不同，保留首个差异。显式运行 `evaluation/run.sh rollout "$B" maven-diagnostics` 从原批独立复算。输出进入 `$B/maven-diagnostics-v2`。该规则包含上述时钟比较，额外允许同一 Java 文件、同一检查器连续的、带 grep 行号的 `[WARNING]` 完整行按内容排序。原 grep 行号序列、完整路径、源位置、警告正文、次数和其他行不变。对截断输出仅解析捕获头部内有完整结尾和下一行边界的组，保持长度、截断标志、接缝和尾部。该规则不能用于 TVCache 合并。两种扩展均绑定原图，并在各自目录生成独立清单。

旧版 Maven 工程图在采样后调整过 guest 解析器配置，见[实测差异](../../improvements/current/results/ACCEPTANCE.md#从首差到可重复回放)。

已有制备后备时，使用上节的 `pin` 及原批次目录 `B`，另开两个运行目录。仅验证时钟时将 `D` 改为 `"$B/log4j"`。从独立分发的三份文件启动时，将解包目录作为第一节的 `B` 即可。

~~~bash
set -euo pipefail
D="$B/maven-diagnostics-v2"
G="$D/frozen/maven-rollout-bpo.json"
for n in 1 2; do
    sudo -n evaluation/run.sh repeat "$B/seed" "$D/check$n"
    "${pin[@]}" evaluation/run.sh replay "$D/check$n" "$G" S --wait zero --cap 12
done
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.replay.verify_fork "$D"
~~~

## IDAX 独立回放

普通新建批次用 `evaluation/run.sh init BATCH`。C 路默认 [batched-report](../setup/README.md#idax-默认配置) 和 indexed，不与诊断、清缓存或读后回收混用。历史通用构建可显式指定 `--opt19-next`。

独立 C4 工程验证只接收 [40N9xYUg](../test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md) 的完整三图审计和原 BPO。制备新批用 `evaluation/run.sh e2e "$B" idax-prepare c4`，当前映射到 `batched-report-prepare`。执行与复算见 [kVXvC4gp](../test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)。`live-report-prepare` 固定 0.5 秒版。两者均只执行 I 一次，复用原 D、I 回执。`terminal.csv` 按实际终验边界核对后段占用，`live.csv` 按分支保留累计后台计数。下节正式入口沿用登记版本。

## 正式系统对照

[清单检查](common/graphs/rollout_inventory.py)按登记范围重建完整列表，核对每题的 BPO、PaTR、TVCache 及复用来源。使用同一批次的 `audit/manifest.csv`、`frozen/` 中的图和固定输入。拒绝缺图、跨批混用、未核验的输入和工程单图。

新批还须核对 Codex 记录的切点、父链、PaTR 剪枝和 TVCache 路径与冻结拓扑一致。回放只执行这套图，不能因自动识别器漏判而重选、跳过或移动切点。真实反馈不符仍在首差停止。C4 的 [设计记录](common/sampling/design.py)随 `codex-design-v1` 冻结。独立准入时从完整三图再验一次。自然主干和补采证据不重复进入系统波次。

| 新登记范围 | 冻结图 | S | D | I | 无探针整图总次数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| C4 或 Maven 单题 | 3 | 3 | 3 | 3 | **9** |
| 八题全量 | 24 | 24 | 24 | 24 | **72** |

每波最多 4 台 VM。BPO 有两个有效切点时各恢复两路，只有一个时从该点恢复四路。没有有效切点时保留记录并停止四路对照。PaTR 每代最多四路，全部同代工具结束后才能执行终验，不加 `SCORE`。TVCache 有四条完整路径，折叠共同前缀后按图逐波恢复。复用已有决策的操作仍在本组实际执行。只对同图的系统成本做配对。

[整批入口](common/replay/suite.py)按冻结清单运行。每图依次执行 S（TrEnv-X 同栈代理）、D（S 每次保存开启 `--clear-cache`）、I（IDAX，`C --handoff indexed`）。D 在一致性确认后、导出 RAM 前尝试清除可安全回收的普通文件页。每组使用 `repeat` 和 `replay` 创建独立运行目录，共用同题只读后备。组前检查零驻留与连续 20 个一秒平稳区间。

## 执行

从仓库根运行。用绝对路径 `B` 指向仓外离线批次，确认本地只读镜像仓库可用且已安装 [clear 构建](../setup/README.md#每次保存清除-guest-普通文件缓存)。首次制备核验图清单、波宽及实际构建，按每 VM 1 vCPU、4096 MiB、buffered、guest expedited 建立 seed。制备与实跑固定 NUMA 0 和 CPU 8 至 54 的偶数编号。以下为 C4 单题，Maven 改用 `prepare maven`，全量改用 `prepare full`。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
evaluation/run.sh e2e "$B" prepare c4
evaluation/run.sh e2e "$B" run "$B/report"
~~~

已有完整制备时跳过 `prepare`。批次的登记调度决定[计时矩阵](common/replay/cost.py)。新批只跑一轮整图，不做页级诊断、反序复测或独立后缀，不启动历史 Maven 专用流程。原协议 C4 分片状态随原有工具响应核验，不读取物理页框。

- [逐组核对](common/replay/receipts.py)命令、持久 shell 反馈、终验、私写隔离、父退出、RAM 层、增量来源、FLUSH、开关读回和资源释放。三组同图、同构建、同后备且时段不重叠。每组核对零模型等待、12 GiB 无交换和实际并发上限。
- 首差、回执缺失、内存上限命中或其他核验失败时停止。保留本组私有证据和全批 `status.csv`。已有组目录只核验，不覆盖或重试。通过核验后自动释放本次新建组的临时运行层，保留释放回执。完成或中断后检查本批进程、句柄、映射、快照与挂载，再按仓库约定释放其余一次性资源。

## 输出与复算

保留原路径上的离线包、`manifest.json`、`seed/target.json`、各运行组的 `target.json`、`ready.json` 和 `replay/` 回执。已有结果只用 `report`，输出路径必须未创建。复算无需再次制备、启动 VM 或调用模型。

~~~bash
evaluation/run.sh e2e "$B" report "$B/recomputed"
sudo -n diff -qr "$B/report" "$B/recomputed"
~~~

| 新批输出 | 核算内容 |
| --- | --- |
| `status.csv` | 保留全部 3 图或 24 图。新批 `diagnostics=excluded`、`solo_paths=0`，每图 `timing=verified` 才完成 |
| `cost.csv` | 单题 9 行，全量 72 行。每行记录系统、图和构建摘要、实际并发峰值 `peak_live`、调用及终验计数、整组峰值、内存积分、并发后继窗口、耗时和块读写 |
| `saves.csv` | 每次实际保存一行，记录最新 RAM 层、保存耗时、增量安装页数与 D 清除计数。清除扫描和确认时间已计入保存，无保存事件时无此表 |
| `effects.csv` | 单题 6 行，全量 48 行。同图相对 S、D 分别计算 `100 × (I / 基线 − 1)`，零分母和未观察的字段留空 |

`successor` 和 `concurrent` 分别取至少一路、至少两路后继同时处在 FORK 完成至 RETIRE 开始之间的时段并集。按整组内存曲线在窗口内积分，三路并发只算一段。窗口为空时总时长和积分为零，均值留空。

**解读边界。** 一次固定顺序不能验证稳定加速或排除顺序影响。新增 RAM 层是累计导出量，整组峰值包括服务、VM 和文件后备。缺少同一时点的物理帧配对和单路对照时，不能从峰值差、镜像差或清除页数推算分叉后消除的重复缓存量。详见[内存对照](../../improvements/current/ADJUSTMENTS.md)。

## 历史批次的对照与复算

保留[Maven 三图](../test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)和[早晚分叉单图](../test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)的原始调度和验收范围。仓内表可运行 `evaluation/run.sh e2e verify maven`。原三图按旧清单执行[旧批命令](#执行)中的 `prepare maven`、`run` 或 `report`。旧协议先做 S、D、I 页级诊断，再按 S/D/I、I/D/S 做两轮无探针计时，另对符合条件的最后分叉做[独立后缀](common/graphs/suffix.py)计时。原三图批共 9 次诊断、18 次整图、54 次独跑。旧批复算还需[诊断事件和帧样本](../checkpoint/rollout/OBSERVATIONS.md)。`sharing.csv`、`diagnostics.csv`、`versions.csv`、`operations.csv` 仅适用于有诊断的批次。

若使用[多深度受控 TVCache](SAMPLING.md#从同批-tvcache-构造多深度受控前缀)，将[执行命令](#执行)中的 `B` 设为独立导出的 `controlled/` 目录。该目录额外要求 `audit/control.json`，先用原清单核对还原的八路原图和另两图，再核对受控树和执行回执摘要。两种输入各自独立，系统对照中不能切换或混用。工程单图的离线扩展仍不可进入对照。

受控图还需核对一份重复显示的 Log4j 报错。在 `maven-module-tree-v5` 中，若一条命令同时显示完整错误行和该行的 `od -An -t x1`，按实际文本重算十六进制，要求每个字节、换行和排版都一致。再仅将原时钟代回两处，要求整个原始反馈的摘要与采样原件一致，之后才按旧规则比较。原始摘要与实际时间仍保留。检查只用于受控 TVCache 的该类完整输出，不能用于截断、独立的十六进制流或不同的错误内容。

同一受控图在一条命令中成功构建两份 JAR 后用 `unzip -l` 检查打包结果。仅对 `JAR_RELEVANT_ENTRIES` 后的完整条目清单逐行代回采样记录的年月日与小时分钟，核对原始整条摘要。两份打包结果、运行输出、字节数、条目数、顺序、文件名和前面的文本必须一致。已有依赖包的时间与内容仍严格比较。两种附加核对都是受控树验证中发现的差异，留存初次失败，原始三图保持不变。

### Maven 三图回放的附加核对

历史批从 A 的 2 vCPU、8 GiB 切换至系统组的 1 vCPU、4 GiB 后，原始读法在 S 停下。[验收](../test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#maven-三策略与多深度前缀树)保留每次首差。后续在相同输入上使用下列附加读法，单独报告结果。它们只作用于回放反馈，不改变采样、构树判等、冻结摘要、工具或终验。

- `maven-runtime-units-v1` 对已登记 Maven 耗时的汇总行识别分钟和秒两种表示，仍核对完整状态、模块和其他文本。
- 以下 JVM 和磁盘空间附加记录只用于旧调度。新批 Maven 沿用耗时单位核对，其他任务不启用 Maven 读法。
- [JVM 诊断读取](tasks/maven/jvm.py)使用独立的 `audit/jvm.json`。在原始采样机执行 `python3 -EB -m evaluation.workloads.tasks.maven.jvm "$B"`，此处 `B` 指含 `controlled/` 的原批。命令从经核验的 A 原件提取少量对象标识，绑定三图摘要和规则版本。分发时连同附加记录复制。系统机不需要 A 的原件。逐事件保留读法与该记录的摘要，复算时核对，独跑投影沿用源图。
- 只在已识别的诊断输出内按一一对应关系还原 `identityHashCode`、工厂、上下文和类加载器标识。保留对象别名关系、类型、状态和相等判断。Log4j 搜索测试配置的候选文件名和打印的 logger 名中也可能带有这个编号。仅当同一份输出中存在相同的上下文名和类加载器编号时才接受。若一条命令还测量了同一调试文件的字节数，只扣回最后 30 行中可见标识的实际长度差，前面的 grep 摘录不重复计算。其他长度差仍停查。保持原始反馈摘要和实际值。
- 仅 PaTR 另带 [`audit/space.json`](tasks/maven/space.py)，由上述同一条命令从已核验的原件生成。仅对已绑定的 `df -P /data /opt /root` 操作，在同一次工具响应中附上 guest 根文件系统的 `statvfs` 可用 KiB。要求三个挂载点均为根目录、三项数值完全相同、与本机独立读数逐 KiB 相符、与采样时的整 MiB 数相同。只还原这三个字段，其他内容及整条反馈摘要必须与原件一致。原始读数和比较读法摘要一起留存。

诊断器将模块上传到 guest 临时文件。内核加载成功后立即删除此次上传，避免改变输入目录清单。计时组始终不安装探针。

### 单独比较 Maven TVCache

**仅适用于历史 Maven 调度。** 在[派生八路](SAMPLING.md#从准备到交付的八路分叉)后，或把同一冻结包解压到新的私有系统目录后运行。下例 `D` 指向派生批次，`S`、`D`、`I` 三种系统的名称和开关与三图实验一致。每台 1 vCPU、4096 MiB，整组 12 GiB，无交换，零模型等待。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
base="$D/controlled"
evaluation/run.sh e2e "$base" tree "$D/tree.html"
evaluation/run.sh e2e "$base" prepare maven
evaluation/run.sh e2e "$base" tvcache-run "$base/report"
~~~

[单图入口](../test1-e2e/maven/scripts/tvcache_compare.py)仍核验三图、原清单及受控树来源。只对 TVCache 做 S、D、I 三组页诊断，再按 S/D/I、I/D/S 执行六次无探针整图。BPO 和 PaTR 在 `status.csv` 中标记为 `excluded`，不跑独立后缀。与三图全量运行分目录。首差留存，核查后再决定是否需要新对照。仅复算已完成的单图回执用以下命令。

~~~bash
evaluation/run.sh e2e "$base" tvcache-report "$base/recomputed"
sudo -n diff -qr "$base/report" "$base/recomputed"
~~~

如果三组共同进度点不足，且有进入长命令前漏采的证据，可在同批制备后备释放前单独执行一轮[保留最近待采进度](../checkpoint/rollout/OBSERVATIONS.md#共享表)的诊断。下面的命令仅适用于已核验的 `maven-t4-stages-v2`，另开三个 `-latest-` 运行目录。只复算省略 `--run`，使用新的输出目录。原始诊断、补充诊断和无探针计时分别保留，见[本批验收](../test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)。

~~~bash
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 /usr/bin/python3 -EBu \
    -m evaluation.test1-e2e.maven.scripts.tvcache_pages "$base" "$D/latest" --latest --run
~~~
