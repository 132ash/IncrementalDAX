# C4 实验指引 · 验证分叉后重复 page cache 的消除

[任务与工程图](c4/README.md) · [Maven 文件页归因](maven/batches/tdBcsxQa/PAGE_CACHE.md) · [采样设计](../../improvements/current/SAMPLING_DESIGN.md) · [系统对照](../../improvements/current/ADJUSTMENTS.md)

**先为 BPO 实现一个切点，在真实语料打包完成、原地解压开始前保存。** 若主干继续修订解压程序且分片仍在，再保存一个较晚的状态。主干结束后，从每个切点各恢复两路，让两对后继有机会在同一波读取同一祖先版本。优先回答两个问题。

1. **相对保留缓存的 S，IDAX 在后继并发时少占多少重复页？** 分开看同一父快照内和不同父快照之间的副本。
2. **即使基线 D 在导出 RAM 前清除了文件缓存，后继重新装入时，IDAX 还能共享多少页？** 用清除、重建和映射的逐页证据回答。另表报告新增 RAM 镜像和整组峰值。

采样 A、工程验证、正式诊断、整图与独跑均固定**每台 VM 1 vCPU、4096 MiB（4 GiB）**，登记、启动和恢复回执都要一致。系统回放整组上限 12 GiB、无交换、`--wait zero`，只去除模型等待，真实执行工具和保存恢复。[当前规格](../workloads/REPLAY.md#模型等待与单机规格)适用于本批，历史 2 vCPU、8 GiB 回执只用于复核。

## 1. 为什么选这两个切点

[旧 C4 工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)第 6 条工具写出两个脚本后就保存。两路各自打包，S 两次都通过 28/28 份反馈，但没有可共同继承的大分片。无需按原规则重采。

[Maven BPO](maven/batches/tdBcsxQa/PAGE_CACHE.md#2-bpo-揭示了两种共享机会)的一个三组对齐点上，S 的 23.18 MiB 冗余中有 21.89 MiB 来自跨父快照。D 的 62.14 MiB 冗余中，39.41 MiB 有清除后重建证据。该点按 D 的最大差额选出，三组交集内 D 对 I 的有效点中位数只有 1.72 MiB。C4 要保留全部观测点，并追踪**最初生成分片的节点**和**每路直接恢复的父快照**。

### C4 的候选状态

保留[原任务](../workloads/tasks/c4/contract.py)和终验。模型自行实现 `compress.py`、`decompress.py`，输入 `/app/c4_sample` 的 9,898 个文件保持不变。预登记一条工作建议，鼓励将真实打包与原地还原分成独立工具调用，保留可用于继续调试的打包目录。建议使用稳定的绝对路径、排序后的文件遍历和确定性的归档元数据。记录提示原文和摘要，不指定算法、命令或后继读取次数。

~~~text
主干    全量打包 → P0 → 修订解码器 → P1 → 原地还原、排错、提交
同波               ├─ a、b             └─ c、d
来源               └──────── 四路都可能读取 P0 封存的分片
~~~

例如 a、b 都读到页 p，可检查同父重建。若 c 也读到 p，且 P1 没有改写它，就能再检验跨父共享。若 c 自行重新打包，即使字节相同也属于新版本。

| 工具返回时的状态 | 保存决定 | 后继还有什么工作 |
| --- | --- | --- |
| 仅写出脚本、通过语法检查、打包小样 | 不占用 BPO 分片切点 | 继续实现或尝试真实打包 |
| **P0，首次全量打包成功** | 从真实输入生成新目录，分片在可封存的增量文件系统中，非空且布局合规，尚未原地还原。在该工具末尾保存 | 各路可独立实现、检查、修复解码器，使用继承的分片验证实际还原 |
| **P1，解码取得新进展** | P0 后首次完成解码器新增、修订或小样排错，已有真实反馈，原打包目录仍在且未见重写，仍有全量还原工作。只再保存一次 | 从更晚的代码状态继续调试或验证，检验 P0 的页能否跨父快照共享 |
| 打包和解压在同一条命令内结束、分片被删除或替换、已提交 | 不从命令内部补切，不把新版本算作 P0 | 保留原轨迹及未命中原因 |

只在完整 TOOL 边界判断。用实际命令、退出状态、反馈和输出目录元数据记录候选，核对每目录最多 30 项、每个普通文件最多 15 MiB，拒绝软链接、空目录和临时评分目录。复合命令只看末尾的零退出不足以证明打包成功。证据不明时跳过并记原因。切点探测不读取分片正文，不插入校验扫描、预热、清缓存或等待。元数据只用于选点，真实文件版本留给独立页诊断确认。

## 2. 先补调度，再启动付费采样

**以下切点是下一步要实现的设计。** 当前 [`--pilot c4`](../workloads/common/graphs/rollout_inventory.py) 仍使用[通用调度](../workloads/common/sampling/rollout.py)。BPO 依赖前三次 `attempt` 后紧接的 `inspect` 或 `prepare`，PaTR 按评分分配后继。`--pilot c4-fork` 只看脚本首次出现。两者均无法指定 P0、P1。

建议为新 `--pilot c4` 登记独立调度版本 `c4-shards-v1`。先实现 P0 与两路恢复，再复用 [Maven 三策略](../workloads/SAMPLING.md#maven-三策略)已有的候选保存和单胜者调度。任务判定放在 [tasks/c4](../workloads/tasks/c4/)，公共部分同步支持登记、在线执行、离线决策复算、冻结、[反馈规则](../workloads/common/replay/replay.py)和回放准入。旧批按原版本读取。

| 策略 | 本批规则 |
| --- | --- |
| BPO，主要看跨父共享 | 沿途保存 P0、P1，每次父退出后恢复主干。主干结束后每个有效点各恢复两路，放入同一波，只继承该点之前的历史。只有 P0 就测两路，没有则保留单路。计入主干全部保存与恢复成本 |
| PaTR，主要看同父共享 | 每代 4 路，最多 4 代。前三代依次以打包进展、解码修订、实际还原反馈为比较边界，已越过的阶段不重做。只在未提交且可继续的路径中按任务进展选一个胜者，平局按路径编号，下一代从同一父代恢复四路。无候选即结束。剪枝与提交均做终验，不用额外评分工具代替后继读取 |
| TVCache，检验多深度共享 | 两路先行、六路独立参考。在线仅提示允许的连续准备前缀，不传递兄弟脚本、分片或答案。精确折叠八路，冻结自然图。要求打包前有早分叉，打包后有深分叉。任一缺失或共享、层次不足时，离线用同批真实轨迹派生受控树，BPO 和 PaTR 保持原样 |

**先用一个切点排错。** 依次完成以下检查，已有同规格、同规则的合格回执可复用。

1. 用本地夹具覆盖 P0、P0→P1、同命令打包后删除、同路径覆盖和无候选。让离线核验从每步证据重算选择，拒绝篡改的父链或切点。将新增用例纳入 `evaluation/run.sh test c4`。公共调度另用 `evaluation/run.sh test rollout`，不跑历史矩阵。
2. 给工程范围 `c4-fork` 单独登记新版 P0 判定，保留旧版回执读法。用一个新工程批验证真实分片在父退出后仍可用，两路各自恢复、操作、提交和终验。核对后继究竟沿用、重打包还是立即删除了分片。若两路都重打包，先查产物是否可用、提示是否清楚，不为凑命中反复采样。
3. 用同一冻结工程图在两个新目录做 [S 无模型回放](../workloads/REPLAY.md#单图工程回放)，确认反馈、终验、私写隔离和释放一致。工程图只验机制，不计入正式三图，也不跑三组成本。

## 3. 一次完成正式三图

### 采样前先排除已知首差

- 按[构建与制备](../setup/README.md#test1-e2e-的构建和制备)核对本地只读 registry、C4 镜像摘要、上游 A 和 `standard-kvm-clear` 的实际安装、后备硬链接与磁盘余量。固定 NUMA 0 和既有绑核范围，独立持久 Bash、无外网，检查进程和信号上限的实际读回。
- 复用 [C4 三次首差](../../improvements/current/results/ACCEPTANCE.md#三次首差与最终交付)与 [Maven 首差记录](maven/batches/tdBcsxQa/ANALYSIS.md#首差和修正范围)。模型可见输出优先用稳定的相对路径、数量、字节数、错误正文和校验结论。长日志留在 VM 内。避免无关的根目录枚举、测速、剩余空间、时间戳和随机临时路径。诊断器清理自己的暂存文件。即使 stdout 一致，打包时间戳或遍历顺序也可能让跨系统分片内容不同。
- 在登记前固定提示、环境、捕获上限和[比较规则](../workloads/REPLAY.md#反馈一致性)。旧 C4 的工程修正和 Maven 的日志规则不自动适用。截断流、命令、退出状态、交付摘要与终验保持严格。先用已知差异做离线反例，尤其检查文件名、分片大小、压缩比和字节内容变化仍会失败。
- 预登记 [TVCache 通用结构目标和用图规则](../workloads/TVCACHE.md)。优先用达标自然图。未达标时主动调整，先验证再锁定系统对照包。只对 TVCache 做这一步。

### 登记、采样、冻结

从仓库根运行。新批使用 EPCC `deepseek-v4-flash`、思考开启、请求 `high`、`native-rollout-v2`。下列命令在新调度实现后使用。第一段先在内存中检查登记，旧实现会在创建批次和调用 EPCC 前退出。只把凭据提供给 `probe` 和 `sample` 的采样客户端。

~~~bash
set -euo pipefail
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
(
    unset EPCC_API_KEY
    /usr/bin/python3 -EB - <<'PY'
from evaluation.workloads.common.graphs.rollout_inventory import registration
rows = registration(pilot="c4", batch_id="0" * 32)
if len(rows) != 3 or any((r.get("schedule"), r["vcpu"], r["memory_mib"]) !=
                         ("c4-shards-v1", 1, 4096) for r in rows):
    raise SystemExit("C4 分片调度或 VM 规格未就绪，停止采样")
PY
)
B=$(unset EPCC_API_KEY; mktemp -d /data/idax-c4-three-XXXXXXXX)
printf 'B=%s\n' "$B"
(unset EPCC_API_KEY && evaluation/run.sh rollout "$B" register --pilot c4)
evaluation/run.sh rollout "$B" probe
(
    unset EPCC_API_KEY
    setfacl -m u:root:--x "$B"
    sudo -n evaluation/run.sh init "$B/upstream" --guest 1x4096
)
evaluation/run.sh rollout "$B" sample
unset EPCC_API_KEY
setfacl -b "$B"
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
evaluation/run.sh rollout "$B" audit "$B/recomputed"
sudo -n cmp "$B/audit/manifest.csv" "$B/recomputed/manifest.csv"
~~~

按登记顺序 TVCache → BPO → PaTR，一次一图，最多四个在途请求。仅重试可证明未执行的决策。已派发命令缺反馈时保留现场，禁止重发。在线结束后撤销本批临时 ACL、隔离凭据和网络。核对三图 3/3、父链、切点证据、原始反馈、所有非零退出和终验。检查 `audit/stability.csv`（若生成）及各图的后继实际工具，标出有无继承分片、解压前后是否改写。只有脚本、没有共读也留在分母，不按收益重抽。详见[异常处置](../workloads/SAMPLING.md#回执异常时怎样处理)。

### 检查 TVCache，必要时调整前缀

先检查完整自然图。八路中至少四路应参与有效分叉，分叉至少落在三个不同的累计 TOOL 深度，且存在祖先和后代都有效的分叉点。**早、晚两种分叉都要有。** 优先利用中段的真实选择形成更多层次，中段不另设门槛。

- **早分叉**至少一处，在首次全量打包尝试之前。两个不同的直接 TOOL 后继各有至少一路在前 1/3 内分叉，含边界。例如第 4 条 TOOL 后分叉，本路总长至少 12 条才计入。
- **晚期深分叉**至少一处，在真实全量打包成功之后，仍保留可继承的分片。两个不同的直接求解动作各自至少一路已走完本路 TOOL 总数的一半。例如在第 12 条 TOOL 后分叉，长度为 20、24 的两路满足深度要求，长度 25 的路径不计。

~~~bash
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.graphs.tvcache_shape \
    "$B/frozen/c4-rollout-tvcache.json"
~~~

若 `natural.meets_target` 为假，或核对命令、反馈与目录状态后发现早、晚分叉任一不成立，按[调整与验证步骤](../workloads/TVCACHE.md#怎样调整同一批轨迹)展开原八路。下表按实采内容分组，不固定步号。

| 阶段 | 可共享的状态 | 从该点分开的真实后继 |
| --- | --- | --- |
| 早分叉 | 合并对 `/app/c4_sample` 位置和目录结构的等价检查 | 一组查看输入规模，另一组检查可用工具 |
| 中段示例 | 在同批某路已有的压缩实现处分组 | 一路先做已有的小样排错，另一路继续全量打包 |
| 深分叉 | 以一路实际成功的全量打包和匹配的解码器为共同祖先，确认输出仍满足 P0 的目录条件和深度门槛 | 一路直接原地还原，另一路先修订兼容该格式的解码器再独立还原，各自继续交付和终验 |

只合并等价准备操作时保留原求解后缀。共享打包过程时标为受控派生，逐路登记源轨迹、切点、修改及后继兼容依据，从干净 A 重跑，实际生成分片。禁止拼接依赖其他编码格式的后缀，禁止搬入别路分片或 BPO 快照。保留全部原始失败和终验。后继是否共读同版页由页诊断另证。

现有受控导出和准入只接受 Maven。触发调整后，在 [tasks/c4](../workloads/tasks/c4/) 落实逐路操作映射、打包证据和解码兼容检查，接入公共导出、图审计和[整批准入](../workloads/common/graphs/rollout_inventory.py)。先用夹具核对部分共享的原图可还原、未登记的后缀改动、不兼容分片或混批会被拒绝，再在 A 上无模型验证全部八路，独立导出受控包。不要直接运行 Maven 的前缀脚本。

~~~bash
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.graphs.tvcache_shape \
    "$B/frozen/c4-rollout-tvcache.json" "$B/controlled/frozen/c4-rollout-tvcache.json"
~~~

在批次验收中记录结构、摘要、调整依据和选择。自然图达标时设 `SOURCE="$B"`。自然图不足且受控树达标并通过核验时设 `SOURCE="$B/controlled"`。确实无法安全构造时记录原因，保留自然图作退化对照。核验首差先停查，不自动切包。

### 系统对照

只向仓外新目录复制批准清单及冻结输入，系统端无凭据、无模型。以下沿用同机路径，`D` 是系统批次目录。

~~~bash
set -euo pipefail
umask 077
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
case "${SOURCE:?先按 TVCache 结构和核验结果锁定输入包}" in
    "$B") ;;
    "$B/controlled") sudo -n test -f "$SOURCE/audit/control.json" ;;
    *) exit 1 ;;
esac
D=$(mktemp -d /data/idax-c4-system-XXXXXXXX)
printf 'D=%s\n' "$D"
mkdir "$D/audit"
sudo -n cp -a "$SOURCE/frozen" "$D/frozen"
sudo -n cp "$SOURCE/audit/manifest.csv" "$D/audit/"
if [[ "$SOURCE" == "$B/controlled" ]]; then
    sudo -n cp "$SOURCE/audit/control.json" "$D/audit/"
fi
evaluation/run.sh e2e "$D" prepare c4
evaluation/run.sh e2e "$D" run "$D/report"
~~~

[统一入口](run.sh)固定同一图、构建和只读镜像后备。S 为保留普通缓存与父 RAM 写时复制的 TrEnv-X 同栈代理。D 为 S 加 `--clear-cache`，在一致性确认后、导出 RAM 前清除可回收普通文件页。I 为 IDAX `C --handoff indexed`，关闭清除。读回实际开关，每组检查冷态和连续 20 个一秒平稳区间。

[整批执行器](../workloads/common/replay/suite.py)先按图依次做 S、D、I 共 9 组页诊断，通过后自动进入两轮 S/D/I、I/D/S 共 18 组无探针整图计时。另按最后一个直接后继均为终局的分叉点逐路独跑，组数为实际后缀数乘 6。无合适切点记 0。沿用登记顺序，不提前单跑正式 BPO，不复制轨迹补宽度。

首处不一致立即停查。保留 `status.csv`、`first-divergence.json`（若生成）、原始回执与未完成分母。核查命令、环境、分片版本和探针干扰，禁止原地修改冻结图、放宽规则或覆盖失败目录。完整回执只需 `evaluation/run.sh e2e "$D" report "$D/recomputed"` 复算。新输出目录须未创建。

## 4. 先交付副本证据，再解释成本

**首张表按图、切点、进度列出同版分片的并发读者和实际副本。** 先用 `versions.csv`、`operations.csv` 确认祖先版本和自主 TOOL 的需求，再用 `diagnostics.csv`、`sharing.csv` 核对同时驻留与覆盖率。评分小样、交付检查、终验临时分片、基础镜像语料、独立重打包、预读邻页及不完整尾页都不能证明分叉后共享。

1. **配对。** 沿用[逐页诊断](../checkpoint/rollout/OBSERVATIONS.md)。按创建节点、文件路径、长度、完整增量页的偏移与内容摘要配对。对齐相同工具进度和完整读者集合，至少两台独立 VM 已在 TOOL 中实际读取并同时持有。只在单次运行内统计稳定物理帧。原地解压若已删除、截断或替换分片，对应旧页停止计入。仅见跨时间多路读，缺少共同观测窗口时报告未知。
2. **算差额。** 在三组交集内，对每页统计系统 X 的不同帧数 `F_X`，冗余 `R_X = 4 KiB × Σ(F_X − 1)`。主报 `G_S = R_S − R_I`，另报 `G_D = R_D − R_I`，基线冗余为正才算消除比例。保留负值。分开报告同父和跨父，按全图去重，切点行不相加。另列两两配对覆盖率。
3. **证明清除后仍能共享。** D 中逐页追溯清除前驻留、同一次清除成功、未继承、至少两路直接后继重新装入且仍驻留。核对 I 对应读者是否实际从增量映射到同帧。分列 `all`、`after_clear`、`after_clear_mapped`，子集不相加。仅凭全体 `G_D > 0` 不能证明清除后的共享。只有 `G_S > 0` 且版本与来源可核实，才支持相对 S 减少重复副本。
4. **看持续性。** 逐图列候选页、配对页、有效点数、进度变化丢弃数、有效点中位数和最大值。无分叉记零，有分叉但观测不足记未知。若读取和删除都在一个 TOOL 内完成，保留覆盖缺口。仅当它妨碍判断时再改进独立诊断的观测时机，不拆命令或人为保活文件。
5. **另表看成本。** 用 `cost.csv`、`saves.csv` 和 `effects.csv` 分轮报告新增 RAM 镜像、保存和清除耗时、首次恢复反馈、整组峰值、后继重叠窗口均值与 GiB·s、块读和墙钟。对照独跑，注明峰值在首次 FORK 前还是之后。离散页差额不能折算为峰值贡献率，也不能和镜像差额相加。

[按任务归档](AGENTS.md)。通用表直接复用。分片筛选、同父与跨父拆分、峰值时段归因需在 `c4/scripts/` 配合 `c4/tests/` 补齐或提取公共逻辑。每批写入 `c4/batches/<批次>/`，主表放 `rollout/`，页表放 `cache/`，附图摘要、首差、清理结果和验收。原始回执与冻结包留在仓外。现有 `e2e verify`、受控前缀导出及树图入口仅支持 Maven。
