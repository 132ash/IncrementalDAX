# C4 实验指引 · 用同批轨迹比较三种分叉图

[任务与工程图](c4/README.md) · [采样与冻结](../workloads/SAMPLING.md) · [系统回放](../workloads/REPLAY.md) · [构建与制备](../setup/README.md#test1-e2e-的构建和制备)

## 新批由 Codex 根据真实轨迹构建三图

**每题保留 BPO → PaTR → TVCache，三张图都由 Codex 设计。** 先采自然主干，分析真实工具和整条路径，再指定从哪里保存、怎样分叉和还需采哪些后继。采样模型自主决定命令。执行器重建前缀、保存和恢复 VM，核对真实父链、反馈和终验。自动识别结果仅供参考，不能以未命中 P0、P1 或固定命令写法为由淘汰切点。

### 1. 先看分片的生命周期

目标是观察父机写出的分片能否由多个后继继续使用，再比较 S、D、I 的整组内存、重叠期内存、RAM 镜像与时延。沿用[原任务和终验](../workloads/tasks/c4/contract.py)，保留 9,898 份输入。不要为了触发识别器而给采样模型规定命令写法。

1. 依[采样设计](../../improvements/current/SAMPLING_DESIGN.md#codex-如何构建三图)独立登记本批输入、模型与三图范围。在上游 A 上跑完一条真实主干。核对每条 TOOL 的退出状态、反馈和根盘读写增量，结合命令和程序找出全量分片的生成、校验、继承、重写和删除位置。根盘计数不等于单文件读写量。
2. 对照[原批逐工具分析](c4/batches/rqWPq8JD/CUTS.md)，原主干 T5 打包后有约 780 MiB 分片，T6 校验后仍能继承，T7 原地还原后对象已变。T5 和 T6 都有理由作为 BPO 候选。T5 后原路先做检查，不能据此声称已有 TVCache 晚期的两个求解后继。旧批未保存，示例步号不移植到新批。
3. 每次续采前记录来源轨迹摘要、分支、父链、完整 TOOL 返回位置、前缀摘要、产物和后继读写依据、取舍及路数。已有可核实的同批快照就按它恢复，否则在干净 A 中无模型复现已完成的前缀。按原始操作、反馈、shell 状态和分片证据逐步核对，首差停查。不得在一条命令中间切分、从别路搬运产物或给后继透露未来操作。

### 2. 三张图分别怎样形成

| 顺序 | Codex 的设计与验收 |
| --- | --- |
| BPO | 在有实质工作剩余的主干上选一处或两处。优先观察同一版本的分片能否跨分支、跨父快照留存。保存后父退出，恢复主干，核对原路提交与终验。主干另计，单点另派四路，双点各派两路，四路同波。记录重新打包、直接还原、未读和失败 |
| PaTR | 读同批来源路径，选出各代可比较的实际工作边界。每代四路，最多四代。只根据各路到边界为止的进展和真实反馈选一个仍可继续的未提交父代，保留选择依据、平局处理及剪枝。无胜者提前结束，末代到提交。全代结束后统一终验 |
| TVCache | 从同批完整提交中手工选四条，按原始操作和反馈精确折叠。按[早中晚规则](../workloads/TVCACHE.md)核对 1+3 → 1+2 → 1+1、前 1/3 的早分叉和后半程两个不同的真实求解后继。只在缺口处补采，最多四条。四路分别在干净 A 上无模型完整复验 |

### 3. 核对来源并锁定三图

每题一个轨迹池，模型只能利用本路和祖先历史。先完成在线补采，保留失败分母，离线先冻结自然图。若需受控 TVCache 树，从同批真实路径派生、无模型复验并另行冻结，保留原图及派生关系。逐图核对设计决定和实际回执，锁定唯一一套三图后才按第 4、5 节比较 S、D、I。每台 1 vCPU、4096 MiB，每波最多四台，每图至少一波四路，三图共九次。可以按共享潜力选场景，不能按实测收益挑图。

**入口状态。** 目前 `--pilot c4` 的 `shared-rollout-v1` 仍会在采样和核验中自动决定切点、胜者及来源。以下原第 1 至 3 节保留给旧批核对，原命令不能完成上述人工构图。后续须让登记、指定位置续采、离线核验和冻结共同支持 Codex 的三图记录。原任务、输入、终验和系统对照保持不变。

<details>
<summary>原 C4 自动采样计划及命令（shared-rollout-v1）</summary>

**下一批按 BPO → PaTR → TVCache 采集，冻结三张图，每图按 S → D → I 冷启动各一次，共 9 次整图回放。** 登记 `--pilot c4`，使用 `shared-rollout-v1`。采样和回放固定每台 VM **1 vCPU、4096 MiB**，每波至多 4 台。回放不重现模型等待，不另跑页诊断、单独后缀或第二轮。

要回答两个问题。首先，父 VM 能否在真实全量打包后、原地解压前留下分片，并产生不同深度的有效分叉。其次，在保留普通缓存的 S 和保存前清缓存的 D 两种基线下，I 的整组内存、后继重叠期内存、RAM 镜像和时延各有何变化。**本轮不测物理页副本数。** 即使 I 相对 D 仍省内存，也不能据此计算分叉后消除重复 page cache 的贡献率。

## 1. 先选有后续工作的切点

[旧 C4 工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)在写出两个脚本后保存，两路分别打包，缺少可继承的完整分片。[Maven BPO 的逐页结果](maven/batches/tdBcsxQa/PAGE_CACHE.md#2-bpo-揭示了两种共享机会)表明，最早生成的依赖在后续分叉时仍可能有效。C4 因此跟踪最初打包位置和每路直接父代，给同父、跨父重读都留出机会。

[任务和终验](../workloads/tasks/c4/contract.py)保持不变。模型在独立的离线 Bash VM 内实现 `compress.py` 和 `decompress.py`，保留 `/app/c4_sample` 的 9,898 个原文件。登记的 [C4 提示](../workloads/common/sampling/flash.py)建议单独执行 `python3 /app/compress.py /app/c4_sample /app/shards`，保留输出以便调试，再单独原地还原。模型自行选择算法、检查和修订步骤。

~~~text
主干    全量打包 → P0 → 修订解码器 → P1 → 原地还原、排错、提交
后继同波           ├─ a、b             └─ c、d
                   └──────── 四路都有机会使用 P0 生成的分片
~~~

| 返回时的状态 | [C4 判定](../workloads/tasks/c4/frontier.py)与使用方式 |
| --- | --- |
| 仅写脚本、语法检查、打包小样 | 继续主干，不占用分片切点 |
| P0，首次可确认的全量打包 | 识别直接调用、真实输入和成功退出，输出位于 `/app` 工作盘的新目录，分片非空，目录每层每处至多 30 项，单文件至多 15 MiB。保存此时的文件和 shell 状态 |
| P1，解码取得新进展 | P0 后解码器新增、修订或小样解码排错有实际反馈，原分片还在且未见重写，仍留有全量还原工作。只再保存一次 |
| 复合命令状态不明、已有或临时输出、分片失效 | 不在命令内部补切。记录跳过原因。替换、删除或重写后，即使同路径又出现同大小的文件，也不恢复原 P0 资格 |
| 切点之后直接提交 | 释放没有后续工具的最后一个候选，保留已发生的保存和恢复成本 |

[持久 shell](../workloads/runner/vm/guest_shell.py)在同一次 TOOL 请求内附带 `c4_frontier`。用命令、退出状态、原始反馈、布局计数和分片是否保留来复算，不读取分片正文，不加评分、校验工具或预热。文件号和时间只在 guest 内辅助判断变化。目录元数据不能证明内容正确、后继读取过分片或多个 VM 映射到同一物理页，交付正确性另由原终验判定。

## 2. 用同一批真实操作构建三张图

[调度](../workloads/common/sampling/shared_frontier.py)只在完整 TOOL 返回后判定进展。[来源核对](../workloads/common/sampling/shared.py)将每个复用决策绑定到原图、分支和步骤。复用时在目标 VM 中实际执行并取得反馈，不搬入其他分支的脚本、分片或快照。分开统计模型请求、复用决策、实际工具和终验。

| 顺序 | 规则 | 验收重点 |
| --- | --- | --- |
| 1. BPO | 沿主干至多保存 P0、P1，每次父退出后恢复主干。主干结束后从两个有效切点各恢复两路，只有一个时从该点恢复四路 | 四路同波执行。无有效切点时保留主干和失败分母，停止四路对照。核对各路继承的真实历史、首次还原、是否另行打包及终验 |
| 2. PaTR | 每代 4 路，最多 4 代。前三代以全量打包、解码进展、实际还原反馈为比较边界。按祖先已到达的阶段向前推进。每代仅选一个未提交的可继续胜者，优先更晚进展，再看成功状态，平局取编号小者。末代到提交，无胜者提前结束 | 仅当历史完全一致才可沿用同批 BPO 提交路径的下一决策。同一来源决策在本代只派给一路。后续反馈不同即停止沿用，按实际历史继续。已提交和剪枝路径均终验，不插入中间评分 |
| 3. TVCache | 从前两图的完整提交路径中选择四条，精确折叠共同前缀。缺少分叉时从相应真实前缀补采，最多 4 条。选定后在四台独立 A 上实际复验完整路径 | 保留每路来源、补采请求和反馈。四路核对完成后才接受树，不能靠修改命令、删步、拼接后缀或选择高收益轨迹达标 |

### TVCache 的早、中、晚三层分叉

[选树器](../workloads/common/graphs/shared_tree.py)要求同一条主路径上有三个递增的二叉切点。四条完整路径依次分成 1+3、1+2、1+1，保留三层快照，回放波次宽度为 `1, 1, 1, 4`。每对路径在分叉处要有不同的实际操作，排除一条路径仅比另一条跳过若干步的情况。

- 早分叉在首次全量打包尝试前，两个直接后继各有至少一路的切点处于本路 TOOL 总数前 1/3，含边界。
- 中间切点严格位于早晚两点之间，来自真实求解选择。例如一支核对编码格式，另一支继续实现。
- 晚分叉要求 P0 成功、分片仍可继承，两个不同的直接求解动作各自已走完所在路径至少一半 TOOL。例如一路原地还原，另一路先修订解码器再验证。

先尽量使用已有完整提交。缺口按实际候选定位，必要时从根独立求解。不重复申请同一前缀。没有合法补采位置、用尽四条仍不达标、或四路复验发生首差，都应停止并保留失败分母。旧 Maven 的八路受控树不参与新批。

## 3. 登记、采集与冻结

从仓库根执行。先按[制备指引](../setup/README.md#test1-e2e-的构建和制备)检查本地 registry、C4 镜像摘要、上游 A、`standard-kvm-clear` 安装、后备硬链接和工作盘余量。使用 EPCC `deepseek-v4-flash`、思考开启、请求 `high`、`native-rollout-v2`。最多四个在途请求。只给 `probe` 和 `sample` 的客户端提供凭据。

参考 [C4 历史首差](../../improvements/current/results/ACCEPTANCE.md#三次首差与最终交付)和 [Maven 首差记录](maven/batches/tdBcsxQa/ANALYSIS.md#首差和修正范围)。优先显示排序后的名称、数量、字节数和真实错误，避免输出临时路径、时钟和剩余空间。固定文件顺序与归档元数据。保留退出状态、截断流摘要、交付摘要和终验，不能为通过回放而事后放宽规则。

~~~bash
set -euo pipefail
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
(
    unset EPCC_API_KEY
    evaluation/run.sh test c4
    evaluation/run.sh test rollout
    /usr/bin/python3 -EB - <<'PY'
from evaluation.workloads.common.graphs.rollout_inventory import registration
rows = registration(pilot="c4", batch_id="0" * 32)
assert [r["strategy"] for r in rows] == ["rollout-bpo", "rollout-patr", "rollout-tvcache"]
assert all((r["schedule"], r["capacity"], r["vcpu"], r["memory_mib"]) ==
           ("shared-rollout-v1", 4, 1, 4096) for r in rows)
PY
)
B=$(unset EPCC_API_KEY; mktemp -d /data/idax-c4-three-XXXXXXXX)
printf 'B=%s\n' "$B"
evaluation/run.sh rollout "$B" register --pilot c4
evaluation/run.sh rollout "$B" probe
(
    trap 'unset EPCC_API_KEY; setfacl -b "$B"' EXIT
    (unset EPCC_API_KEY && setfacl -m u:root:--x "$B" &&
        sudo -n evaluation/run.sh init "$B/upstream" --guest 1x4096)
    evaluation/run.sh rollout "$B" sample
)
unset EPCC_API_KEY
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
evaluation/run.sh rollout "$B" audit "$B/recomputed"
sudo -n cmp "$B/audit/manifest.csv" "$B/recomputed/manifest.csv"
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.graphs.tvcache_shape \
    "$B/frozen/c4-rollout-tvcache.json"
~~~

同版本已有合格的离线测试回执可复用。仅对可证明未执行的决策重试。已派发但没有反馈的工具不得重发。失败时保留账本、派发记录、部分轨迹与现场，按[异常处置](../workloads/SAMPLING.md#回执异常时怎样处理)核账。用新目录运行 `evaluation/run.sh rollout "$B" audit "$B/incomplete"` 可检查缺项。在线结束后撤销临时 ACL，离线隔离网络和凭据。

冻结前后均核对三图 3/3、完整父链、阶段证据、所有复用来源、非零退出、交付及终验。检查 TVCache 的四条来源、三个累计深度和分片状态。只锁定本批一套冻结包。没有共读、未通过终验或没命中预期切点的情况保留在分母，不能按收益重新采样。

</details>

## 4. 只跑九次整图

系统端只接收批准清单和完整冻结输入。以下沿用同机路径，`B` 是已核验的采样批，`D` 是新的系统批次目录。

~~~bash
set -euo pipefail
umask 077
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
D=$(mktemp -d /data/idax-c4-system-XXXXXXXX)
printf 'D=%s\n' "$D"
mkdir "$D/audit"
sudo -n cp -a "$B/frozen" "$D/frozen"
sudo -n cp "$B/audit/manifest.csv" "$D/audit/"
evaluation/run.sh e2e "$D" prepare c4
evaluation/run.sh e2e "$D" run "$D/report"
~~~

[统一入口](run.sh)核对图摘要、同一系统构建和只读镜像后备。[整批执行器](../workloads/common/replay/suite.py)按 BPO、PaTR、TVCache 逐图执行一轮 S、D、I。S 是保留普通缓存与父 RAM 写时复制的 TrEnv-X 同栈代理。D 在相同基础上启用 `--clear-cache`，于一致性确认后、导出 RAM 前清除可回收普通文件页。I 使用 IDAX `C --handoff indexed`，关闭清除。

每组独立冷起，固定 NUMA 0 与绑核范围，核对后备初始驻留为零和连续 20 个一秒平稳区间。整组上限 12 GiB、无交换，`--wait zero` 仅移除模型等待。真实执行工具、保存、父退出、恢复、同步及释放。首差、触及资源上限或释放异常时停查，保留 `status.csv`、原始回执和首差记录。已完成的整批只需 `evaluation/run.sh e2e "$D" report "$D/recomputed"` 离线复算，输出路径须未创建。

## 5. 验收和解释

| 表 | 要核对的证据 |
| --- | --- |
| `status.csv` | 三图均为 `timing=verified`、`diagnostics=excluded`、`solo_paths=0`。缺项仍按 3 图、9 组报告 |
| `cost.csv` | 9 行。逐图比较实际并发、工具数、终局与通过数、峰值、均值、GiB·s、后继重叠期、块读、墙钟和首次反馈。无重叠窗口时报告未覆盖 |
| `saves.csv` | 逐次保存核对新增 RAM 镜像、耗时、D 的清除计数和 I 的交接计数。累计写出量与瞬时内存峰值分开列示 |
| `effects.csv` | 6 行。按图分别对 S 和 D 报告 `(I / 基线 − 1) × 100%`，负值表示该指标降低。保留反向结果和缺失值 |

每组只有一次观察，报告本批差异和覆盖范围。没有逐页配对证据时，将同版共享、清除后重建及其对峰值的贡献列为未测。按[目录约束](AGENTS.md)把精简表、图摘要、来源与补采记录、首差和验收放在 `c4/batches/<批次>/`，主表放 `rollout/`。原始日志和冻结包留在仓外。核对本批进程、VM、句柄、挂载、映射、打开文件与磁盘占用，释放本批一次性资源，保留复算所需证据。
