# 开放式 rollout 的三组离线回放

[执行约束](../../improvements/current/ADJUSTMENTS.md) · [采样与输入核账](SAMPLING.md#采样入口与范围) · [阶段验收](../../improvements/current/results/ACCEPTANCE.md) · [清除版构建](../setup/README.md#每次保存清除-guest-普通文件缓存) · [逐页诊断口径](../checkpoint/rollout/OBSERVATIONS.md)

## 模型等待与单机规格

本阶段的 rollout 回放不重现模型请求、重试或排队耗时。[冻结导出](common/graphs/portable.py)移除模型等待事件，[执行器](runner/run.py)要求 `--wait zero`。工具命令、工具自身的等待、VM 启停、保存恢复和分支同步仍然实际执行。历史其他类型的图可以有不同的等待策略。

新采样、单图工程回放和正式回放均为每台 VM 1 vCPU、4096 MiB。正式组上限仍为 12 GiB，无交换。历史单图的 2 vCPU、8192 MiB 回执仅按原配置核验。旧图在新规格上重新执行时另开运行批次，保留原输入和首差，不能沿用旧回放结论。

## 反馈一致性

新批在登记时固定 [tool-feedback-v1](common/replay/replay.py) 的规则、正则摘要和捕获上限。回放不调用模型。同一图离线核验和实际执行共用比较器。

| 记录 | 比较方式 |
| --- | --- |
| 原始反馈 `expected` | 按图逐条执行原命令，核对退出状态、信号、工作目录和 Bash 开关摘要、子 shell 标志、标准输出与错误、截断标志。C4 工程图还检查两份脚本的状态。TVCache 只按完整操作和原始摘要折叠 |
| 长输出与解码损失 | Maven 三图新调度每条流最多捕获 524,288 字节，其余各批按原登记捕获 24,576 字节。发生截断或出现替代字符时，VM 还返回总长度及全流 SHA-256，按原始字节摘要严格核对。模型单次可见上限另为 12,288 字节 |
| 自主 `TOOL` | 仅为命中规则的完整流另存 `replay_expected` 与 `replay_rules`。通用规则识别长文件清单日期、测试汇总耗时、三行 Bash 计时和 pytest 的实例标识。保留测试数量、结果、路径、文件大小和同一流内的对象引用关系 |
| Maven 工具 | 额外识别 Maven 汇总、Log4j 时钟、指定调试行中已知类型的对象编号，以及同源文件同检查器的相邻完整编译警告换序。保留 grep 行号序列、位置、正文和重复次数 |
| `SCORE`、`ARTIFACT`、`VERIFY` | 始终使用原始摘要，评分、产物和终验不应用工具规则 |

持久 Bash 启动时固定 `RES_OPTIONS=attempts:0`，避免外网关闭后 DNS 缓存改变工具报错。采样和回放分别保留实际反馈。完成时复核原始和比较摘要。首次反馈不符立即停查，私有 `first-divergence.json` 按实际完成次序记录图、路径、操作号、错误类别和预期及实测摘要。缺失响应时从失败事件和私有日志核对派发状态。不要修改图或替换命令。

Maven 三图在首次冻结时另行绑定日志格式 `maven-log-view-v1`。采样时发现三种排版。对 `grep -n` 的完整 `[INFO]` 汇总行，保留十进制行号和匹配行的冒号或上下文行的连字符。对 `exit=数字 stdout=…| stderr=` 的单行记录，仅在出错流为空且有结尾分隔符时，逐段解析以竖线替换换行的日志。对行首的 `stdout=` 和 `stderr=` 及其 `INFO_`、`DEBUG_` 变体，保留标签，单独解析其后的日志消息。三种格式都用采样登记里的消息正则，编号、分隔符、标签、正文、状态和顺序仍须匹配。图内的 `presentation` 和清单的 `presentation_digest` 固定格式，`stability.csv` 单列 `numbered-info`、`pipe-log` 和 `stream-label`。该补充晚于采样登记，原始摘要、前缀合并和任务终验不变。

[Maven 三策略](SAMPLING.md#maven-三策略)的采样、诊断、计时和独跑都在每个冷启动的 guest 内设定并读回进程与待处理信号上限 8192，设置 `MAVEN_OPTS="-XX:ActiveProcessorCount=1 -XX:+UseSerialGC -Xmx1024m"`、`SOURCE_DATE_EPOCH=1704067200` 和 `PYTHONHASHSEED=0`，后继继承真实状态。启动回执核对上限和环境配置摘要。模型仍可按题意配置 shell，真实命令和结果均需复现。采样和回放的 VM 规格不同，仍需检查是否观察了资源、系统版本及不稳定日志等信息。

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

## 正式系统对照

**[试点](../../improvements/current/ADJUSTMENTS.md#先做哪几张图)先做 Maven，按需另做 C4。** 每批的全部图先通过冻结复核，再按同图、同后备做三组诊断。诊断通过后才做两轮反序计时。下表为计划组数，独跑后缀另计。

| 独立批次 | 输入 | 冻结图 | 页级诊断 | 无探针整图计时 |
| --- | ---: | ---: | ---: | ---: |
| Maven 或 C4 单题试点，每批 | 1 | 3 | 9 | 18 |
| 后续八题全量 | 8 | 24 | 72 | 144 |

[清单检查](common/graphs/rollout_inventory.py)按登记重建图和输入的完整列表，逐图核对试点的登记摘要，拒绝额外输入、缺图与跨批混用。系统测试端需要仓外批次目录 `B` 下的 `audit/manifest.csv`、`frozen/` 中的冻结图和对应输入，不需要原始采样、历史模型回答或任何 API 凭据。旧图、残缺图、未核账的完整图及来自另一批次的独跑投影均不可用。

若使用[多深度受控 TVCache](SAMPLING.md#从同批-tvcache-构造多深度受控前缀)，将下面的 `B` 设为独立导出的 `controlled/` 目录。该目录额外要求 `audit/control.json`，先用原清单核对还原的八路原图和另两图，再核对受控树和执行回执摘要。两种输入各自独立，系统对照中不能切换或混用。工程单图的离线扩展仍不可进入对照。

受控图还需核对一份重复显示的 Log4j 报错。在 `maven-module-tree-v5` 中，若一条命令同时显示完整错误行和该行的 `od -An -t x1`，按实际文本重算十六进制，要求每个字节、换行和排版都一致。再仅将原时钟代回两处，要求整个原始反馈的摘要与采样原件一致，之后才按旧规则比较。原始摘要与实际时间仍保留。检查只用于受控 TVCache 的该类完整输出，不能用于截断、独立的十六进制流或不同的错误内容。

同一受控图在一条命令中成功构建两份 JAR 后用 `unzip -l` 检查打包结果。仅对 `JAR_RELEVANT_ENTRIES` 后的完整条目清单逐行代回采样记录的年月日与小时分钟，核对原始整条摘要。两份打包结果、运行输出、字节数、条目数、顺序、文件名和前面的文本必须一致。已有依赖包的时间与内容仍严格比较。两种附加核对都是受控树验证中发现的差异，留存初次失败，原始三图保持不变。

### Maven 三图回放的附加核对

本次从 A 的 2 vCPU、8 GiB 切换至系统组的 1 vCPU、4 GiB 后，原始读法在 S 停下。[验收](../test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#maven-三策略与多深度前缀树)保留每次首差。后续在相同输入上使用下列附加读法，单独报告结果。它们只作用于回放反馈，不改变采样、构树判等、冻结摘要、工具或终验。

- `maven-runtime-units-v1` 对已登记 Maven 耗时的汇总行识别分钟和秒两种表示，仍核对完整状态、模块和其他文本。
- [JVM 诊断读取](tasks/maven/jvm.py)使用独立的 `audit/jvm.json`。在原始采样机执行 `python3 -EB -m evaluation.workloads.tasks.maven.jvm "$B"`，此处 `B` 指含 `controlled/` 的原批。命令从经核验的 A 原件提取少量对象标识，绑定三图摘要和规则版本。分发时连同附加记录复制。系统机不需要 A 的原件。逐事件保留读法与该记录的摘要，复算时核对，独跑投影沿用源图。
- 只在已识别的诊断输出内按一一对应关系还原 `identityHashCode`、工厂、上下文和类加载器标识。保留对象别名关系、类型、状态和相等判断。Log4j 搜索测试配置的候选文件名和打印的 logger 名中也可能带有这个编号。仅当同一份输出中存在相同的上下文名和类加载器编号时才接受。若一条命令还测量了同一调试文件的字节数，只扣回最后 30 行中可见标识的实际长度差，前面的 grep 摘录不重复计算。其他长度差仍停查。保持原始反馈摘要和实际值。
- 仅 PaTR 另带 [`audit/space.json`](tasks/maven/space.py)，由上述同一条命令从已核验的原件生成。仅对已绑定的 `df -P /data /opt /root` 操作，在同一次工具响应中附上 guest 根文件系统的 `statvfs` 可用 KiB。要求三个挂载点均为根目录、三项数值完全相同、与本机独立读数逐 KiB 相符、与采样时的整 MiB 数相同。只还原这三个字段，其他内容及整条反馈摘要必须与原件一致。原始读数和比较读法摘要一起留存。

诊断器将模块上传到 guest 临时文件。内核加载成功后立即删除此次上传，避免改变输入目录清单。计时组始终不安装探针。

## 执行

从仓库根运行。系统端只需要完整的离线包、本地镜像仓库和已安装的 [clear 构建](../setup/README.md#每次保存清除-guest-普通文件缓存)。用绝对路径 B 指向含 `audit/` 和 `frozen/` 的新私有目录。Maven 受控图直接用解包目录或原始批次的子目录 `controlled/`。采样和 A 端验证已结束，模型凭据已移除。首次制备按清单校验范围，保存安装清单，再按 1 vCPU、4 GiB、buffered、guest expedited 建立 seed。制备与实跑固定 NUMA 0 和 CPU 8 至 54 的偶数编号。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh e2e "$B" prepare maven
evaluation/run.sh e2e "$B" run "$B/report"
~~~

C4 用 `prepare c4`，全量用 `prepare full`。已有完整制备时跳过 prepare。保留同一后备与原清单，已有结果只用 report 复算。运行示例与覆盖范围见[Maven](../test1-e2e/maven/README.md)和[C4](../test1-e2e/c4/README.md)。

[整批入口](common/replay/suite.py)先按清单逐图执行独立的 S、D、I 三组[诊断](../checkpoint/rollout/diagnose.py)，试点共 9 组，全量共 72 组。逐组核验后再进入[无探针计时](common/replay/cost.py)。S 为只共享基底的同栈代理，D 为同一代理且每次实际保存开启 `--clear-cache`，I 为 `C --handoff indexed`。诊断在同一执行器上附加 file_rq 和宿主页框采样。计时使用 `evaluation/run.sh repeat` 和 `replay`，每个试次新建独立目录并执行组前检查。两类回放均使用原冻结图、零等待、每 VM 1 vCPU 和 4 GiB、整组 12 GiB、无交换、20 个连续一秒平稳区间和同任务的只读镜像后备。

- 每张完整图第一轮按 S、D、I，第二轮反序，整图计时试点共 18 组，全量共 144 组。图即使没有共享、提前结束、工具报错或交付失败也保留。每图另选按冻结图次序最后一个直接后继均为终局的真实分叉点，各后继分别生成[单路投影](common/graphs/suffix.py)。按同一三组两轮执行，第二轮同时反转后缀次序。独跑重建原祖先链并执行原命令和原检查，后缀窗口从该路 FORK 开始到 RETIRE 完成。没有这种分叉时 `solo_paths=0`，不制造额外分叉。
- [回执核对](common/replay/receipts.py)重算命令、含持久 shell 状态的反馈、退出状态、隔离、父退出、RAM 层、增量来源及保存释放顺序。核对实际构建、开关、零驻留、FLUSH、资源释放、组间无重叠和同一后备。单独保留真实耗时及慢样本，不把探针数据混入成本。
- 发生首处分歧、回执缺失、资源上限异常或其他核验失败时立即退出。保留组目录内的反馈、失败事件和原始回执，`status.csv` 列出未完成项。已有目录只核验，不覆盖或自动重试。先查明失败原因，核对本批进程、挂载、快照、打开文件和磁盘占用。归档核验所需材料后，按仓库约定仅释放本批一次性资源。

正式批优先使用 `suite run`。每个新建组在核验成功后释放自己的临时运行层，保留释放回执、只读后备和完整的 `replay/` 证据，包括帧样本与事件流。预留这些诊断数据的磁盘空间。失败组、已有目录、单独的 `diagnose` 和纯复算不自动清理。

### 单独比较 Maven TVCache

在[派生八路](SAMPLING.md#从准备到交付的八路分叉)后，或把同一冻结包解压到新的私有系统目录后运行。下例 `D` 指向派生批次，`S`、`D`、`I` 三种系统的名称和开关与三图实验一致。每台 1 vCPU、4096 MiB，整组 12 GiB，无交换，零模型等待。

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

## 输出与复算

仅复算时执行下列命令。需要原路径上的冻结输入、批准清单、构建清单、`seed/target.json`、各组的 `target.json`、`ready.json` 和 `replay/` 回执，含[诊断流及帧样本](../checkpoint/rollout/OBSERVATIONS.md)。不需要再次制备、启动 VM、联系模型或保留独跑派生图。输出目录必须未创建。

~~~bash
evaluation/run.sh e2e "$B" report "$B/recomputed"
~~~

| 输出 | 核算内容 |
| --- | --- |
| `status.csv` | 保留登记的全部 3 图或 24 图，逐图记录诊断和计时状态、独跑后缀数。仅全表两阶段均为 `verified` 时完成。 |
| `sharing.csv` | 每图、基线、共同进度点、分叉点及子集的读者、覆盖率、冗余、增益和消除比例。无分叉为零，未配对留空。整图只取去重后的单点最大值。离散观测不估算驻留积分。 |
| `diagnostics.csv`、`versions.csv`、`operations.csv` | 诊断覆盖、增量文件及版本页、清理状态、后继跨时间需求，区分 TOOL、评分、交付摘要与终验。跨时间需求不能替代并发帧数。 |
| `cost.csv`、`saves.csv` | 整图与独跑分行。新增 RAM 按每次实际保存的最新层累计。清除扫描与复查已包含在保存耗时。恢复到首个 TOOL 反馈只统计有 TOOL 的恢复。每组列出整图峰值、时延、工具 p95、GiB·s 及后继窗口。 |
| `effects.csv` | 同图同轮相对 S、D 各自计算 `100 × (I / 基线 − 1)`，零分母或未观测项留空。独跑不并入整图估计。 |

`successor` 和 `concurrent` 分别取至少一路、至少两路后继同时处在 FORK 完成至 RETIRE 开始之间的时段并集。按整组内存曲线在窗口内积分，三路并发只算一段。窗口为空时总时长和积分为零，均值留空。独跑的跨分支共享为零。全组内存还包括服务、后备和 RAM，不能据此反推共享帧数，也不能把共享增益与父 RAM 的变化相加。

共享表中的 `no_fork` 也涵盖每个保存点至多只恢复一路的链。真实分叉却无共同进度点记 `unaligned`，没有完整帧对记 `no_observed_pair`，两类都保留未知增益。`unaligned_S`、`unaligned_D`、`unaligned_I` 按各组未对齐的时点统计候选页观测次数，同一页跨时点可能重计，不能换算成驻留量。`after_clear` 的覆盖率以 D 已确认直接后继共同重建的页为分母，两边帧不完整或读者不齐也进入分母。
