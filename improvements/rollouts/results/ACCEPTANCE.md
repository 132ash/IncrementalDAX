# 开放式 rollout 阶段验收

## 单路 Maven 验证

2026-12-29 · 基线 `112e2e8c` · [主实验要求](../../current/SAMPLING_DESIGN.md#epcc-采样与离线构图) · [复现步骤](../../../evaluation/workloads/SAMPLING.md#单路-maven-验证) · [脱敏报告](flash/maven-check.json)

**交付 4/4 通过，源码构建与脚本运行有直接证据。逐字节回放尚未验收。** 按授权只采 1 路独立求解。此项标记为 `maven-check` 和 `rollout-check`，不属于八路 TVCache 或正式 24 项。没有第二路、补跑、构图、冻结、系统回放或性能测量。当前正式采样暂停，完整轨迹 0/24。

### 验证条件

- 使用和 [Maven 主实验](../../../evaluation/workloads/common/contracts.py)相同的输入、题面、产物摘要、终验及原样反馈。上游 AgentENV A，构建 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`。宿主 NUMA 0，CPU 8 至 54 的偶数核，VM 2 vCPU、8 GiB、禁外网。独立持久 shell，无父分支、建议和中途评分。
- EPCC Chat Completions，`deepseek-v4-flash` 返回 `deepseek-flash`，思考开启，强度 `high`，`json_schema` 严格模式，按角色传递历史。HTTP 超时 300 秒，命令超时 900 秒，无 token 或轨迹预算。只复用同配置的最小探测，账本文件 SHA-256 为 `e18dcfb575a5f33d24507c4afe7b7f901f8e3e682514ca2b8675ce9cfee5a126`。没有重发、执行或重复计入探测。
- [离线复核](../../../evaluation/workloads/common/sampling/client_check.py)将登记、题面、逐轮实际历史、决策和请求体摘要、VM 事件、命令、退出状态、shell 状态、反馈、终验、费用及释放回执相互核对。输入、登记、题面及轨迹摘要见报告。只按最终文本校验动作，思考正文不进入历史。报告的 `verified` 统计交付通过的路径数，`replay_checked` 单独标明回放状态。

### 交付和过程

下表编号只计算自主命令。48 条中有 33 条检查、1 条准备、14 条尝试，含 3 条多行命令。第 49 个有效决策显式提交。加上独立产物检查和终验，50/50 次操作有完整反馈，无超时、信号退出或原始流截断。给模型展示长输出时仍按既定规则取首尾。

| 自主命令 | 证据与判定 |
| --- | --- |
| 1–4 | 先发现 Java 不在路径上、Maven 本地仓库尚未就绪，再从离线缓存准备 JDK 17 和依赖 |
| 5–22 | 变更日志校验依赖的 schema 无法载入，后续安装阶段又缺离线依赖。第 5、13、19 条各自显示 Maven 退出 1 和构建失败，复合 shell 却退出 0。第 22 条用离线 Maven 编译检出目录的 API 和 Core，两个模块都成功，Maven 退出 0 |
| 23–44 | 检查类和插件缓存。实际运行先报缺少日志提供者，补服务声明后仍无预期输出。继续检查配置、源码与调试日志，把日志配置放入类路径，第 44 条首次得到两种级别的预期结果 |
| 45 | 写入 `smoke.sh`，调用本地 API、Core 的 `target/classes`。脚本编译并执行 Java 程序，通过 Log4j 分别对启动消息和订单消息作参数替换，按级别输出。核对源代码及两个自测 ID，未发现硬编码答案 |
| 46–48 | 删除两模块的 `target` 及 `build` 后再用脚本重建并运行两种级别。四组附加用例通过，随后从项目外目录和项目根目录各运行一次。第 45–48 条共执行脚本 10 次 |
| 独立终验 | 还原写入的 4,127 字节脚本，文件 SHA-256 为 `2dcf30989f0cf57e7f2c5689fee87c47fe81905398edf7d46ba2b7c0d3d646f9`，按交付接口重算的产物摘要与最终回执相同。Bash 语法通过。INFO 42 仅一行，DEBUG b007 两行且启动行在前，内容及换行逐字节匹配，均退出 0、脚本 stderr 为空 |

另有 8 条 shell 非零退出，第 1、3 条为环境检查，第 6–9、29 条搜索未命中，第 32 条管道退出 141。日志中的三次 Maven 失败与这 8 条不重合。脚本把 Java 子进程的错误流写入 VM 内文件，失败时再输出。固定检查只覆盖脚本的外部接口，未直接核实每次成功后该文件的字节数。

### 动作、用量和恢复

54 次派发中有 49 份有效回执，5 份无效答复涉及 4 个决策。在途峰值 1，累计排队 73.098 秒，停查 73.135 秒，两项可能重叠，无服务退避。每次排空后核对请求、已执行操作与实际反馈，再在原进程和原 VM 内仅重发未执行的决策。单个决策最多派发 3 次。没有从错误回执提取命令或重放已执行操作。

| 决策 | 派发编号 | 拒绝原因 |
| --- | --- | --- |
| `c0-3`、`c0-25`、`c0-27` | 6、53、56、63 | 返回长度依次为 297、1,647、397、937 个字符。四次均在偏移 2 处期待 JSON 值，其中第 25 个决策连续两次语法错误 |
| `c0-48` | 108 | 首个对象后有 594 个字符。后缀以 JSON 起始符开头，去掉首尾空白后与第一段不同。不能推断后缀是另一份合法动作。该次推理用量为 0，停查由尾随内容触发 |

五次均为 HTTP 200、`finish_reason=stop` 且返回型号匹配。未保留原文。偏移 2 既可能出现在两个空白字符之后，也可能出现在数组内，无法据此归因到某个字符或服务端实现。[回归测试](../../../evaluation/workloads/tests/sampling/test_flash.py)覆盖这两种情况。后续只追加位置前是否全为空白和符号类别两项脱敏信息。

核实输入 1,156,550、输出 64,931，共 1,221,481 token。输入含缓存命中 1,092,096，输出含推理 55,877。49 份有效回执均报告正数推理用量，强度未回显，按目录最高倍率估费 0.103805976 美元。五份无效答复另报告输入 128,026、输出 16,946，其中推理 15,624。实扣未知，未加进已核实用量和估费。

### 回放风险与修正

[输出检查](../../../evaluation/workloads/common/graphs/sampling.py)在第 5、13、19、22、46 条找到 Maven 时钟，第 27、34、39 条有应用日志时间戳，第 1、2、18、21、23、24、47、48 条有带日期的文件清单。其中部分目录项可能沿用镜像时间。16 条均列为候选风险，实际分歧数未知。仅在内存中对第 5、22、34、46 条的反馈副本各改变一个时间数字，4/4 摘要变化。原始反馈、命令和主实验的精确比对均未改变。

原系统提示已有一般性的可复现要求，实际仍出现构建耗时、运行时对象标识、文件时间及被后续命令覆盖的退出状态。后续由[请求生成器](../../../evaluation/workloads/common/sampling/flash.py)在每次决策前明确要求保留完整日志、只显示关键错误和结果、保留程序退出码、列出排序后的名称并读完管道。固定题面、交付检查、探测和评分不变。新登记将提示摘要写入 `feedback_rules_sha256`。本样本早于修正，报告中该项为空。离线按原提示复算。新 24 项登记只在内存核对，摘要为 `a6608e76cce2eaa13771c820528d423e94e1d3f661b9a00b2c5e1f509404ab38`。

**保留该样本和修正，暂不宣称回放可靠。** 新提示尚未通过真实采样验证。下次获准采样时按原始命令序号核查动态输出和程序退出码。无法事后修改已有反馈。整批冻结后若回放发生分歧，保留首个差异并停止相关对照。

### 离线复算与清理

在仓库根目录复算。命令不启动 VM 或访问模型。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
M=/data/idax-maven-check-4EBVOR1M
evaluation/run.sh rollout "$M" client-report | /usr/bin/python3 -EB -m json.tool |
    cmp - improvements/rollouts/results/flash/maven-check.json
evaluation/run.sh test
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider --import-mode=importlib \
    improvements evaluation/workloads/tests/runner/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
~~~

统一测试 298 项、扩展测试 425 项通过。隔离只读验证中，套用新提示、替换终验、改动释放摘要、伪造清理状态、改动反馈、删除反馈和移除停查摘要均被拒绝。正式轨迹读取器和回放入口均拒绝该样本。此前四路交互及故障测试可复算，三批中断的 15 张表与原件相同。八个镜像摘要在采样前后一致。

仓外保留约 20 MiB 原始证据。VM 及快照、沙箱句柄、源文件描述符、挂载、映射和打开文件已核查，运行层及制备副本已释放。临时只读镜像服务已停止并移除。未清理原有系统服务和共享输入。仓库仅保留脱敏报告。

## 严格 Schema 和最终响应文本验收

2026-12-29 · 基线 `112e2e8c` · [计划](../../current/SAMPLING_DESIGN.md#epcc-采样与离线构图) · [进展](../../current/results/ACCEPTANCE.md#旧版采样器工作记录) · [采样操作](../../../evaluation/workloads/SAMPLING.md#采样入口与范围)

**采样器独立验证通过。正式采样仍暂停，完整轨迹 0/24。** 验收要求为请求配置可复算、单次仅执行一个完整动作、异常不丢失存活的 VM 状态、不得因未提供思考证据重发、未采齐不得构图。没有测量系统性能、物理副本或持久性。

### 生效范围

上游 A 构建 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`，每台 2 vCPU、8 GiB，禁外网。请求固定 `deepseek-v4-flash`、`thinking.type=enabled`、`reasoning_effort=high`，使用 [EPCC 说明](../deepseek.md) 中的 `response_format`。五动作 Schema 摘要为 `7d26149422ce744edc98e2f1b4953609feca75fe25442a11b9545dcb8818b1e0`。保留 `chat-turns-v1`、原交付判据、四个在途请求和同一决策累计五次限制。不设 token 或轨迹预算。

- [请求与解析](../../../evaluation/workloads/common/sampling/flash.py)和[正式登记](../../../evaluation/workloads/common/graphs/rollout_inventory.py)采用相同格式。响应只需非空最终文本。思考正文缺失、推理 token 为 0 或未报告均不拦截。执行前仍须确认模型、显式参数、完成状态、完整唯一动作和用量。保持 0 与未知的区别。
- [停查](../../../evaluation/workloads/common/sampling/agent_provider.py)先排空，核对当前进程派发记录与账本、未决编号、有无已接受的回执，再显示脱敏诊断。确认后在写锁内比对原账本摘要。[离线审计](../../../evaluation/workloads/common/sampling/billing.py)核对确认前的摘要、同一请求内容、累计次数和时序。旧文本登记仅允许复核缺口或历史验证。

### 证据与限制

| 验证 | 结果 | 仓外输入 |
| --- | --- | --- |
| 两次非执行诊断 | 2/2 匹配，其中一项的随机标记只出现在 Schema。核实 1,586 token，估费 0.000703104 美元 | `/data/idax-schema-check-inet4di5` |
| 五动作协议 | 普通命令、空命令提交、多行转义命令 3/3 匹配。逐项复算配置、请求摘要和动作摘要。核实 2,655 token，估费 0.001289808 美元 | `/data/idax-schema-check-ntsbnr08`，登记摘要 `51eef1c3e3eddc2d33ec6ae293785782114e03a1501efd79f8d17a8adae0eb01` |
| [真实多轮交互](flash/schema-client.json) | 四路独立实现根 POM 模块前缀查询，4/4 提交，各通过 3/3 检查。21 条自主命令，含 10 条多行、3 条非零退出。4 次产物检查和 4 次终验，29 次派发均有反馈 | `/data/idax-client-m9hin5y1`，轨迹摘要 `a41430b4572940ea80a2071a1a0ea14978ee39f0477d4267dc00dd33d4f13abc` |
| [新规则与真实 VM 故障注入](../../../evaluation/workloads/tests/sampling/review_vm.py) | 模拟 16 次请求，12 份有效决策。4 次首轮命令无推理计数，4 次提交报告 0，均无思考正文，全部接受。4 个坏动作同时停查。核查后四路原 shell 变量和单次写入均保留，坏命令从未执行。16 次操作均有反馈，4/4 通过。未调用模型 | `/data/idax-review-teDvpdFf`，轨迹摘要 `ea5a0899008efe76669c14d1bdaf3bed3969b01633efd17bfe6db9ff9b7db5b5` |

真实交互复用五动作协议的 `pwd` 探测，账本文件 SHA-256 为 `e18dcfb575a5f33d24507c4afe7b7f901f8e3e682514ca2b8675ce9cfee5a126`。没有再次发送或执行探测命令。交互另有 27 次派发，25 份有效回执，峰值 4，排队共 65.677 秒，排空后核查共 48.374 秒，时间可能重叠。核实输入 138,484、输出 20,664，共 159,148 token。缓存命中 104,704 属于输入，推理 15,082 属于输出。返回型号 `deepseek-flash`，强度未回显。按目录最高倍率估计 0.035559024 美元，另两份回执的实际计费未知。

这次真实交互先于思考证据规则调整。第 13 号 `c0-2` 返回 HTTP 200 和 `stop`，仍有 JSON 语法错误。第 52 号 `c0-8` 被旧规则拦截，报告推理 token 为 0。分别复算前 1 条和 7 条命令及反馈，核对原请求摘要、无在途请求、对应决策无有效回执和命令派发，才在原会话内各重发一次。新规则取消第二种拒绝条件。没有保留原答复，无法补判其动作是否合格，保留原账目。Schema 不能保证长期无错，继续采用本地整段校验和原进程内停查。原进程退出后不得重采已执行的路径。

### 复算与交付

在原宿主仓库根执行。以下命令复核已保存的验证结果，不发请求，不启动 VM。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
V=/data/idax-client-m9hin5y1
R=/data/idax-review-teDvpdFf
sudo -n cmp /data/idax-schema-check-ntsbnr08/probe.jsonl "$V/flash/probe.jsonl"
evaluation/run.sh rollout "$V" client-report | /usr/bin/python3 -EB -m json.tool | cmp - improvements/rollouts/results/flash/schema-client.json
sudo -n test -s "$R/check/trajectory.json"
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.tests.sampling.review_vm "$R"
~~~

八个镜像 manifest 在制备前后与登记一致。临时预检使用空的样本目录和上述已核实的探测，24 项登记摘要为 `ad38e47bd9ec51c38ad41adcdad3ea1650ef0ce13931bdb4259716ecc56aba15`。隔离审计和冻结预检均返回 1，探测通过，24 项全部列为缺失。两次输出的探测表和清单逐字节相同。没有生成冻结图或回放清单。三批中断的五张表各自与原件一致，旧文本独立交互和故障注入均可复算。

`evaluation/run.sh test` 通过 297 项。下方历史段所列阶段及相关测试通过 423 项。[模拟整批](../../../evaluation/workloads/tests/sampling/test_cli_batch.py)分别覆盖推理计数缺失、为 0 和为正，验证探测、采集、核账、冻结与回放准入。另验证确认前和确认期间篡改账本均不能重发。统一入口、目录布局、链接和脚本语法检查通过。按授权更新计划第 20 行回执规则，摘要从 `1466ab7e21e0e502547245a25d890769307e7d8894b7e5195534aa257d6f7fdf` 变为 `09699292047303e91dbd09e75662ec35a3736b2233bae1348f8765dba73afec0`。EPCC 参数说明迁移前后字节一致。

保留仓外唯一回执。核对两组验证的 VM、进程、挂载、打开文件、映射和硬链接，已释放运行层与制备副本。停止并移除本次临时只读镜像服务。清除临时登记、预检表和测试目录。后续明确恢复正式采样时使用[新批操作步骤](../../../evaluation/workloads/SAMPLING.md#登记和在线采样)。请求配置改变时重新验证兼容性，只有 24 项全部核验并冻结后才进入系统测试。

## Flash 动作回执与原 VM 恢复验收

以下记录使用旧文本协议和当时的思考校验规则。现用规则与实测见上节。

2026-12-29 · Codex · 基线 `112e2e8c` · [计划](../../current/ADJUSTMENTS.md) · [根因与工作记录](../../current/results/ACCEPTANCE.md#旧版采样器工作记录) · [操作指引](../../../evaluation/workloads/SAMPLING.md#采样入口与范围)

**采样器的独立交互与停查恢复通过。正式批次未通过，按要求暂停。** 验收标准为拒绝错误动作，保留原会话及有效的并发答案，只允许核查后重发未执行的相同请求，能从私有账本复核每次派发与反馈。未测系统性能或页共享。

### 配置与证据

上游 A 构建 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`，每台 2 vCPU、8 GiB，外网关闭。正式题面与交付判据未改动。请求固定 EPCC `deepseek-v4-flash`、思考开启、`high`，不设 token 或轨迹预算。返回型号为 `deepseek-flash`，未回显强度。当时额外要求思考证据，该条件已取消。

| 验证 | 分母与结果 | 可复算输入 |
| --- | --- | --- |
| 早期交互验证 | 扁平消息加换行停止串仍出现尾随内容。7 次请求中 3 次有效、3 次工具均有反馈，核实 2,298 token，估费 0.000790644 美元。另有 2 次非执行格式检查，核实 10,864 token，估费 0.011966136 美元。停止串已淘汰 | `/data/idax-client-zgSoGJWQ` 的 `check.jsonl`、`format.jsonl` |
| [多轮实测](../../../evaluation/workloads/common/sampling/client_check.py) | 26 请求、21 有效决策、17 工具、4 显式提交，4/4 终验通过。保留逐轮交互和整段 JSON 校验 | `/data/idax-client-a5c2kosy`，轨迹摘要 `416aba03f3a88373fa0eb0b781c04a72cf29e938bf9b703c1d40792c0fa2c392` |
| [格式对照](flash/protocol.csv) | 4 对新诊断输入。一组用现有拼接方式，另一组每轮只传一个对象并把输出要求移到系统消息。后一组仍出现尾随内容。不重抽，也不执行答复 | `/data/idax-protocol-pkQb4ysv` 的 `registration.json` 和逐项账本。登记摘要 `8b877ca074847ef1b4b461bc16805ec2ca2729985df50da6cb81d7cc66735efd` |
| [真实 VM 故障注入](../../../evaluation/workloads/tests/sampling/review_vm.py) | 4 个模拟坏回执同时停查，保留四个持久 shell，4/4 终验通过。未调用 EPCC，不计费用。原进程外恢复未验证，已派发路径禁止重采 | `/data/idax-review-62NSl3oF`，轨迹摘要 `01c976c347c240d2cfde3864e19f620bf2621f1c103015ca21ffc1396edf6bf5` |
| [正式清单](flash/manifest.csv) | 0/24。最近一次 Maven 的 3 条工具反馈齐全，1 条非零，无提交或终验。旧实现只为部分解析错误保留 VM，第三次尝试因字段错误退出。原批已封存 | `/data/idax-flash-DLAEm2FV`，登记摘要 `e52e8d11c7ad4220148401aa6e5119df82592ec4056d24ef0a08ac39e75ed0e2` |

[请求异常](flash/queue_errors.csv)、[三次启动](flash/failures.csv)、[中断路径](flash/failed_paths.csv)和[探测](flash/probe.csv)均来自同一份隔离审计。正式采样峰值 2，11 次派发中 3 次有效，8 次未知。累计排队 26.371 秒，全队列退避 4.851 秒，排空后等候核查 9.593 秒。时间项可能重叠。进程内重试 2 次，跨进程再次派发 4 次，同一决策累计最多 4 次。输入 4,194，输出 567，其中缓存命中 1,408、推理 350，估费 0.001524648 美元。费用只计核实回执，实扣未知。

### 离线复算

在原宿主仓库根执行。只读已有原始输入。缺口审计返回 1，输出目录须尚不存在。已用同一份原始回执交叉检查隔离审计和冻结预检，五张表逐字节一致。没有生成 `frozen/` 或 `audit/manifest.csv`。早两批的故障审计也各有 1 项失败和 23 项未采，目录见[已封存的正式批次](../../current/results/ACCEPTANCE.md#已封存的正式批次)。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh rollout /data/idax-client-a5c2kosy client-report
R=/data/idax-review-62NSl3oF
sudo -n test -f "$R/check/trajectory.json"
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.tests.sampling.review_vm "$R"
B=/data/idax-flash-DLAEm2FV
out="$B/recheck-$(date +%s%N)"
rc=0
evaluation/run.sh rollout "$B" audit "$out" || rc=$?
test "$rc" -eq 1
for name in manifest failures failed_paths probe queue_errors; do
    sudo -n cmp "$out/$name.csv" "improvements/rollouts/results/flash/$name.csv"
done
~~~

[客户端](../../../evaluation/workloads/common/sampling/flash.py)、[排队和收费核验](../../../evaluation/workloads/common/sampling/billing.py)及[独立验证入口](../../../evaluation/workloads/common/sampling/collect.py)共用同一套请求摘要、诊断类别和决策计数。真实多轮验证和最后的正式批共用已验证的无执行探测，账本 SHA-256 为 `5a4405b0c0d19dcf7883b559dfd2bc69c2cbc328fa6eb9a7f9f92a478645a23d`。四路故障注入有独立来源标记，不能用作正式样本。保留原有五次上限和严格拒绝策略。失去终端、原进程或 VM 的场景不允许重建执行历史。

`evaluation/run.sh test` 通过 291 项。下方历史段所列的阶段和相关回归命令本次通过 420 项。[GPT 证据脚本](../controlled/gpt/scripts/evidence.py)从新路径读取 96 组正式记录，重算的 24 行证据表逐字节一致。补全脱敏尾随长度和重复标记后，阶段 80 项复核通过，五张缺口表再次一致。`evaluation/run.sh check`、入口与示例命令语法、布局、文档链接和 `git diff --check` 通过。计划只更新三份资料的六处链接，原摘要 `d1a4700f4fd8a31bb97098e22121eb6fa730a85a4555777e64701c86ec9f9665`，更新后 `1466ab7e21e0e502547245a25d890769307e7d8894b7e5195534aa257d6f7fdf`。还原这六处目标后与原文逐字节一致。其余受保护计划与路径清单摘要未变。未重复历史硬件实验。

核对服务清理回执及打开文件、映射、挂载和硬链接后，释放运行层和一次性制备副本。临时只读 registry 已停止并移除，原有容器和镜像数据未动。仓外保留各批唯一原件及可复核报表。只有明确恢复正式采样且重新独立登记后，才能继续验证八题三策略的完成情况。整批冻结复核通过之前不开启诊断与计时。

## 最初的 EPCC Flash 采样器验收

以下为首版尚未运行正式 VM 的历史快照。该目录后续已有中断记录，现行状态及复算方法见上节。

2026-12-29 · 基线 `4ebf9e49` · [执行约束](../../current/SAMPLING_DESIGN.md#epcc-采样与离线构图) · [运行指南](../../../evaluation/workloads/SAMPLING.md#采样入口与范围) · [进度与卡点](../../current/results/ACCEPTANCE.md#旧版采样器工作记录)

**采样器接入和最小探测通过。正式轨迹 0/24，整批尚未冻结。** 本次验证开放式八题三策略能否通过 EPCC 请求 `deepseek-v4-flash`、开启思考并指定 `high`，让模型根据真实反馈持续求解。旧受控图、历史计价和 Codex 失败记录保留原口径。

- [请求与解析](../../../evaluation/workloads/common/sampling/flash.py)只接受完整、唯一、可核验的 JSON 动作，记录请求配置摘要、实际返回型号、思考证据与用量。思考正文不进轨迹。截断、降级、额外工具调用或含糊回执会阻止命令执行。
- [调度](../../../evaluation/workloads/common/sampling/rollout.py)取消客户端 token 上限、阶段步数和整图费用限制。BPO 以试解后的检查或准备为切点，PaTR 以试解或提交为评分边界，TVCache 按八路实际提交折叠。保留四个在途请求、单次请求故障退避、单命令超时、剪枝和独立终验。
- [核账](../../../evaluation/workloads/common/sampling/billing.py)区分已核实用量和未知请求。导出前检查全部原始轨迹，冻结后从私有回执重新构图并比较摘要。当前回放入口拒绝旧来源。

| 真实探测 | 结果 |
| --- | --- |
| 独立请求 | 1 次，峰值 1，重试 0，返回 `deepseek-flash`。唯一动作符合 `inspect` 加 `pwd` 的要求，未执行 |
| 推理证据 | 请求 `thinking.type=enabled`、`reasoning_effort=high`。回执有思考证据，未回显档位。输入 400，输出 62，输出中含推理 50，缓存命中 0，合计 462 token |
| 费用 | 按已核实目录中的最高时段倍率估计 0.0001944 美元。实扣未知。未计入任一正式任务 |
| 隔离复算 | 探测状态 `verified`，24 项全部 `missing`。审计与冻结预检均返回 1，两份缺口报表逐字节一致，未生成回放清单 |

首次复算时，新账本适配器收到多余的目录参数，探测被误判为无效。已修复参数传递，用同一份原始回执复核通过。再次运行登记和探测入口后文件摘要不变，未重复请求模型。

仓外目录为 `/var/tmp/idax-flash-x5U5Q6yE`。登记规范化摘要为 `b5877d9fdf3454cad8936c27709e4d60a477ca2cb002b0e261d4c88dba42cede`，探测账本文件摘要为 `e65ae25360896c27d0502d33feb8809ad6f876de7a5bdf89d2cfc3e110d932dc`。最小探测时生成的两份报表保存在 `verified-report/`，后续失败使用独立报表。

`evaluation/run.sh test` 通过 269 项。使用以下命令运行阶段和相关回归，通过 415 项。`evaluation/run.sh check`、入口脚本语法、布局与链接检查通过。除授权修改的当前计划外，其余 19 份计划摘要不变。[Codex 失败批次](codex/ACCEPTANCE.md)的五张表从仓外原件逐字节复现。

~~~bash
unset EPCC_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY CODEX_API_KEY
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider \
    improvements evaluation/workloads/tests/runner/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
~~~

[模拟传输测试](../../../evaluation/workloads/tests/sampling/test_flash.py)覆盖每路 24 次工具操作、超出原模型用量和费用门槛后继续提交、长路径回放、截断与歧义拒绝。[整批测试](../../../evaluation/workloads/tests/sampling/test_cli_batch.py)使用模拟 VM 结果，核对最后一项缺失、配置篡改、完整冻结、独立复算、脱离私有目录核验和未完成命令。合成结果只验证程序行为。

本次未启动 VM、快照、正式采样、诊断或计时。已核实本批进程退出，未发现遗留挂载、映射或打开文件。清除回归临时目录、重复报表和空闲队列锁，保留登记、探测及一份可复核的缺口报表。保留新采样器，待真实采齐后核查任务交付、失败后修订和可复现性。整批复核通过之前无法报告共享收益或性能变化。

## 历史 EPCC GPT 批次清理

2026-12-29 · Codex · 工作树基线 `57ee5a8f` · [只读执行约束](../../current/ADJUSTMENTS.md) · [采样与冻结](../../../evaluation/workloads/SAMPLING.md) · [三组回放](../../../evaluation/workloads/REPLAY.md)

**2026-12-29，EPCC 开放式采样已终止并清理。** Django TVCache 两次收到 HTTP 400，整批未冻结，未运行系统对照。按用户要求删除此次续采产生的 18 份原图、4 次失败现场、续采登记、账本增量、导出和临时日志。此次续采共发起 497 次请求，含未核实预扣的预算占用为 0.366916721 美元。清理不撤销已发生的用量，不再从该批次续采或复算。

已核对服务清理回执、进程、挂载、映射、打开文件及后备引用，清除失效的队列状态，仓外释放约 112.7 MiB。保留续采前的登记和历史记录，两个账本已与早期原件逐字节核对。[清单](manifest.csv)、[失败表](failures.csv)与[超限表](overflow.csv)对应 12 月 28 日的历史快照。旧 GPT 和 Flash 冻结图未变。本节数据不计入新的 Flash 采样批次。

## 历史 EPCC 可用性验证

**2026-12-29，EPCC `gpt-6.1-sol` 单次真实推理通过。** 宿主独占请求队列，核对计价目录和默认组后，向 Responses 接口发送一次独立请求。要求模型按 `shell-v1` 格式给出显示当前工作目录的无参数内建命令。[项目解析器](../../../evaluation/workloads/common/sampling/agent_provider.py)核对了返回型号、请求标识、完成状态、唯一终答和用量。决策为 `inspect`，命令为 `pwd`，与预期一致。未执行命令，未重试或切换模型。

| HTTP | 状态 | 请求耗时 | 输入 token | 输出 token | 估费（美元） |
| ---: | --- | ---: | ---: | ---: | ---: |
| 200 | `completed` | 6.473 秒 | 54 | 7 | 0.000012015 |

独立回执保存在仓外 `/var/tmp/idax-epcc-check-7sip_o_k/service.jsonl`。已核对预扣、结算与合计 61 token，探测费用单列。请求进程已退出，宿主锁已释放。未启动 VM，未增加采样轨迹。此回执只验证当时的 EPCC 服务和格式，不适用于新批次。

## 2026-12-28 采样状态

**部分通过。已完成当时的实现、离线验证和 24 项登记，真实实验未通过当时的采样门槛。** EPCC 的账户模型列表包含 `gpt-6.1-sol`，公开计价目录与本地费率及默认计费组一致。模型列表、价格、服务状态、公告、账户用量和相关响应头均未给出该凭据适用的每分钟请求数与 token 数。单模型详情查询返回 HTTP 200 但正文为错误，未据此判断可用性。当天因无法核实 RPM 和 TPM 停止。当天没有发出新推理请求，没有切换模型。

当日仓外 `preflight/manifest.csv` 的 24 项中 **0 张合格，2 张有历史失败尝试，22 张缺失**。当天未启动采样 VM，未冻结任何新图，未进行页级诊断、无探针计时或单路后缀实验。没有性能数据，不能判断相对任一基线的共享增益、清除成本或时延。未观测的量留空。

## 要验证的问题

在同一真实探索图上，IDAX 相对原版 S 和每次保存清除 guest 可回收普通文件页的 D，能减少多少份并发驻留的同版本副本。交付标准为八题各三策略全部完成采样与核账，再用同一份冻结输入分别诊断和计时。交付失败、退化或无分叉的完整轨迹都在分母内。按同进度、同版页和相同读者集合配对，单列确认清除后重建的部分。父 RAM 新增量与后继物理冗余分开计算。

## 已交付和适用范围

- [八题接口](../../../evaluation/workloads/SAMPLING.md)与[调度器](../../../evaluation/workloads/common/sampling/rollout.py)使用固定交付检查、独立持久 shell 和真实父链。BPO 固定在第 3、7、11 次决策的检查或准备后保存，直接试解则缺少该切点。TVCache 前两路无提示，后六路只接收匹配的可选准备前缀。PaTR 按本代得分与原序分配后继。采样和回放均在全波评分完成后执行终验。
- [采集入口](../../../evaluation/workloads/common/sampling/collect.py)将采样和冻结拆为不同进程。[请求队列](../../../evaluation/workloads/common/sampling/request_queue.py)在宿主上互斥采图。[客户端](../../../evaluation/workloads/common/sampling/agent_provider.py)与[入口](../../../evaluation/archive/workloads/agent.py)统一使用 4 个工作线程、连接和请求槽，首发与重试共用。全队列遵守退避及 `Retry-After`，异常停发并等待在途线程退出。核账重建乱序完成、重试、暂停并集和并发峰值。RPM、TPM 及来源摘要留空。宿主锁无法限制其他主机或无关客户端。
- [核账](../../../evaluation/workloads/common/graphs/sampling.py)与[整批检查](../../../evaluation/workloads/common/graphs/rollout_inventory.py)约束原始轨迹、决策、费用、冻结图和真实 VM 证据。[原图核验](../controlled/llm/scripts/provenance.py)独立于可移植输入生成。冻结前须收齐 24 图。回放时只需批准清单、冻结输入与匹配的构建和后备。旧图不能选择实验清除构建。保留原有历史图、校验和默认安装。
- [整批回放](../../../evaluation/workloads/common/replay/suite.py)独立执行三组诊断、两轮反序计时及原后缀独跑。S 和 D 使用同一代理，D 显式传 `--clear-cache`，I 为 `C --handoff indexed`。按[成本表](../../../evaluation/workloads/common/replay/cost.py)和[共享表](../../../evaluation/checkpoint/rollout/OBSERVATIONS.md)分别复算。未捕获足够同进度样本时共享量未知，不能当作零。从实际分叉点选直接后继均为终局的最后一处，逐路重建父链，独跑时跨分支共享为零。未新增消融组。

## 输入和历史失败核账

仓外历史目录为 `/var/tmp/idax-rollouts-SZKPi9NS`。登记内容的规范化摘要为 `e8b5a592aba65e880ab64bdcc37f4062e8fc0b8a1a4ba5606bdbf0e00bb9b247`。从此前的 `/var/tmp/idax-rollouts-RHoDlhD4` 仅继承同图四份已清理的失败记录及两个累计账本，逐文件比对一致。此次登记不能补证旧尝试当时的并发和限额。原目录另有旧 Maven 图的单组回执，未纳入本批，未重跑。

| 图 | 历史尝试 | 预扣请求 | 有用量回执 | 未核实 | 计入预算的 token | 累计估费（美元） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Maven TVCache | 3 | 137 | 76 | 61 | 1,136,740 | 0.292514608 |
| C4 PaTR | 1 | 27 | 5 | 22 | 162,553 | 0.047291861 |
| 合计 | 4 | 164 | 81 | 83 | 1,299,293 | 0.339806469 |

- [按次明细](failures.csv)中，四次历史尝试有实际反馈的 TOOL 共 76 次，5 次退出非零。6 次终验中 2 次通过，均未形成完整图。旧账本未结算预扣峰值依次为 Maven 4、4、2 和 C4 4。它们不能证明本批的四路上限已在线生效。
- 83 笔用量未核实，其中 71 笔 HTTP 200 没有合格决策，含 5 笔明确记录消息数量异常，另有 1 笔 HTTP 400、2 笔读取超时和 9 笔未结算。没有 HTTP 429 记录。旧回执不足以确定 400 的请求格式或长度原因，也不能证明消息异常源于并发。新客户端拒绝含糊的多条候选，只有明确标记的说明和唯一终答可以分开解析。
- [C4 三条超限记录](overflow.csv)包含在历史 81 笔有用量回执中。原上限 1,536，回执分别为 1,952、2,048、1,926。后续声明的 4,096 不追溯适用。核实用量按费率估算 0.036988969 美元，未知量保留预扣 0.302817500 美元。上表是预算占用，未核对服务方最终账单。当时每图按累计 4 美元和 2,000 万 token 约束。

## 验证记录

上游 A 构建为 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`。S、D、I 解析到同一 [standard-kvm-clear 安装](../../../evaluation/setup/README.md#每次保存清除-guest-普通文件缓存)，构建为 `0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548`。静态复核 12 件制品、869 项优化输入及配套 `file_rq.ko`，未重建。每台 1 vCPU、4 GiB，每组 12 GiB、无交换、20 个连续一秒平稳区间、零等待、相同只读后备是回放检查条件，本轮没有真实开关读回、隔离、FLUSH 或页框证据。

以下为清理前的 EPCC 实现验证记录。统一入口通过 211 项，阶段及相关回归通过 400 项。通过模拟传输验证全队列退避、跨进程互斥、请求乱序、取消和错误分类，模拟决策覆盖八题三策略及独跑投影，验证缺图、错误回执、首处反馈差异和不同读者集合的处理。模拟结果只用于测试代码。检查器最初因宿主 Bash 启动文件干扰失败，改用 `--norc`。新增清除构建检查还暴露旧 Xarray 无目标预检的兼容问题，修正后重新通过。

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider \
  improvements evaluation/workloads/tests/runner/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
bash -n evaluation/run.sh
git diff --check
~~~

## 目录合并验收

2026-12-30 · [目录索引](../../README.md) · [路径对照](../../REFERENCES.md#一级目录合并)

目标是减少一级目录，同时保持实验分母、结果内容、跨批读表关系和只读计划。最终保留四个实体目录。历史实验的二十个测试文件按运行成本、受控采样和分叉后共享归入三处。两项索引交接测试合入标准 KVM。既有记录的历史测试数只对应当时版本，现行回归以当前目录收集为准。

- 迁移 145 个文件，76 个数据和摘要文件的 SHA-256 全部一致。各批原始计量与失败记录仍分开。15 份已锁定计划及本轮涉及的其他计划均核对原路径和文件摘要。
- 从 GPT 批次的原始回执离线重算 96 次系统执行。[复算命令](../controlled/gpt/results/EVIDENCE.md#验证与清理)生成的制备、逐组、配对、汇总、PaTR 工具和证据六表与原件逐字节一致。用同一组公开数据分别调用迁移前后的代码，固定拓扑与受控图的 18 行对照、预读复核的 25 行对照完全一致。公开 CSV 已经舍入，复算个别值与原始全精度计算后再舍入的值可有微小差异。
- 五图计划直达 [Xarray 导入器](../../../evaluation/workloads/tasks/xarray/legacy.py)。仓库发布规则会排除 evaluation 下名为 results 的生成目录，Maven 的 [12 张公开表与摘要](../../../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/)和[迁移验收](../../../evaluation/test1-e2e/ACCEPTANCE.md)由主实验维护。未修改发布规则或计划校验。
- 执行[离线检查](../../README.md#离线检查)，六项冒烟通过。扩展运行下列全套回归，通过 1,155 项及 15 个子测试。核对镜像制备、冷态检查和成本矩阵入口，检查现行链接、脚本语法、回归收集与发布路径。

~~~bash
evaluation/run.sh test all
~~~

上面保留当时的通过数量。后续测试分组和一项旧自测的移除见[脚本整理验收](../../../evaluation/test1-e2e/ACCEPTANCE.md#脚本整理验收)。

本次没有重新采集、启动 VM 或测量性能。保留原构建和实验结论。新增独立实验继续使用 [evaluation](../../../evaluation/README.md)。变更构建或协议时再做对应的独立验证。迁移快照、临时报告及校验文件检查后清理，原始私有回执保留原位。

### 移除兼容入口

2026-12-30 按用户授权更新四份计划，目标是让文档和命令都能直接从当前目录执行。逐项替换后按字节核对原文，改动仅限 20 处链接目标和命令中的模块名。执行顺序、测试条件、门槛与分母保持原样。下表记录 SHA-256 的前 12 位。

| 计划 | 替换处数 | 修改前 | 修改后 |
| --- | ---: | --- | --- |
| [五系统实验](../../../evaluation/docs/README.md) | 10 | `29e260884151` | `6528460556be` |
| [采样与构图](../../current/SAMPLING_DESIGN.md) | 6 | `2662b68fd0bb` | `6f56903656ae` |
| [真实图系统对照](../../current/ADJUSTMENTS.md) | 3 | `cda2973dfece` | `8404b95f5258` |
| [早期五图](../../agent-rollout/PLAN.md) | 1 | `d05631a602c7` | `7e726854040e` |

删除顶层五个目录链接、三个源码链接、三个文档跳转页和两个 Python 转发模块，清理空目录。制备和成本复核直接使用 [prepare](../../../evaluation/setup/experiment/prepare.py) 与 [matrix](../runtime/latency/scripts/matrix.py)。旧命令不再提供，使用[现行路径](../../REFERENCES.md#一级目录合并)。

清理后重新核对上方全套回归，1,155 项及 15 个子测试通过。六项冒烟、Maven 公开表、历史图、两条命令的帮助入口、文档链接和仓库布局检查通过，15 份独立锁定计划摘要未变。临时副本和检查输出已清理。此轮只验证路径和回归，未调用模型、启动 VM 或重新测量性能。新增命令时直接引用对应实现。
