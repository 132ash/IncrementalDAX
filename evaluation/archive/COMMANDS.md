# 历史实验与诊断命令

[当前主实验](../test1-e2e/README.md) · [历史工作负载](workloads/README.md)

**[C4 双方案交付](workloads/README.md#c4-双方案交付)** 让两路 agent 自由选择压缩实现，每份交付物分别用于生成校验清单和原地恢复。[分阶段对照](../../improvements/rollouts/sharing/delivery/results/ACCEPTANCE.md)将第一次分叉前的成本和候选保存、四路交付分开。

**[两路独立 shell 的 Log4j2 任务](workloads/README.md#log4j2-离线开发)** 使用现有 Maven 镜像。两路共享同一个离线开发环境，自主决定访问哪些文件。用 [S、M、I 三组回放](../../improvements/rollouts/sharing/refill/results/ACCEPTANCE.md)区分父代主动交接和分叉后的按需重建。

**[GPT 多分支采样和两系统复测](../../improvements/rollouts/controlled/gpt/results/ACCEPTANCE.md)** 在 24 张 `gpt-6.1-sol` 图上比较 IDAX 和 TrEnv-X 的同栈基础镜像共享代理，完成两轮换序。全部 48 对的峰值内存几何平均下降 14.66%。用 `evaluation/run.sh view /绝对路径/图.html --branch-gpt` 查看 [GPT 图](../workloads/graphs/branch-gpt/digests.csv)与每步决策。见[运行与结果查看](../docs/branching.md)、[采样](../../improvements/rollouts/controlled/gpt/results/sampling.csv)、[逐组](../../improvements/rollouts/controlled/gpt/results/runs.csv)、[配对](../../improvements/rollouts/controlled/gpt/results/pairs.csv)与[汇总](../../improvements/rollouts/controlled/gpt/results/summary.csv)。

**[Flash 多分支 EPCC 图与两系统实测](../docs/branching.md)** 为八项任务各采样三种探索图。BPO 使用提前确定的切点，TVCache 离线合并八条完整轨迹，PaTR 依据过程分扩展、续跑和剪枝。用 `evaluation/run.sh view /绝对路径/图.html --branch` 查看路径和实选参数。见[冻结摘要](../workloads/graphs/branch/digests.csv)、[采样核账](../../improvements/rollouts/controlled/branching/results/sampling.csv)和[逐图配对](../../improvements/rollouts/controlled/branching/results/pairs.csv)。

**[五系统主实验](../docs/README.md)** 固定 24 张 EPCC 图，预制镜像，每组独立核验宿主平稳和后备零驻留，排除模型等待。当前可回放 A、S 和 I（命令为 C 加 `--handoff indexed`）。S 代表 TrEnv-X 的基础镜像共享策略。原生 Firecracker + XFS reflink、E2B 尚待适配。运行条件见[逐组复核](../../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md)。

**[EPCC 采样与配对回放](../docs/agent.md)** 使用[八个任务的 24 张图](workloads/README.md#epcc-八任务运行图)。真实模型根据 VM 反馈选择受限工具的参数。拓扑由三种搜索策略指定。用 `view 输出路径 --agent` 浏览冻结图，离线回放使用 `--wait zero`。见[逐次决策](../../improvements/rollouts/controlled/llm/results/decisions.csv)、[性能与验收](../../improvements/rollouts/controlled/llm/results/ACCEPTANCE.md)。

[SQLite PATR 与 DistilBERT 时延复核](../../improvements/rollouts/runtime/stream/results/ACCEPTANCE.md)复用上述四张冻结图，分别报告同一份后备文件上的内核对照、换序复核与独立设备诊断。原 24 张图的性能表保留原构建和原始测量。

**[受控端到端回放](../docs/replay.md)** 使用[六个任务的十八张图](workloads/README.md#运行图)，在同一[按需预读构建](../setup/README.md#基础镜像按需预读)上比较仅共享基础镜像的 S 和完整 IDAX。一次制备两臂全部镜像，分两轮反序复用，逐次核验初始驻留和回放结果。见[验收](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md)和[逐图对照](../../improvements/rollouts/runtime/readiness/results/summary.csv)。

[早期负载筛选](../docs/workloads.md#单轮选型)记录历史图集。[首读实验](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)与[仅保留批读优化的内核](../setup/README.md#仅保留批读优化的-guest)用于机制复测。

[真实 Agent rollout 初测](../../improvements/agent-rollout/results/ACCEPTANCE.md)对照上游 A 和标准 KVM 上显式选择的 IDAX C。[原计划](../../improvements/agent-rollout/PLAN.md#真实任务初测范围)限定五张图每臂各一次，均显式传 `--wait zero`，内存上限按图设置。核对已有结果可直接[离线复算](../../improvements/agent-rollout/results/ACCEPTANCE.md#复算五图)。[文件小图](../../improvements/standard-kvm/results/CURRENT.md)单独报告。

[C4 四次发布实验](workloads/README.md#c4-四次发布实验)展示 `record … c4 bpo-release`、`init … --guest 1x4096`、C 的 `--handoff journal` 与 `--handoff discard` 及独立的 `--audit-release`。这些显式选项用于[缓存热度与跨代共享探索](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md#缓存热度与归还)，常规图与开关保持原样。

[按写入索引交接](workloads/README.md#按写入索引交接)使用独立构建 `--standard-indexed buffered --guest-expedited`，在同一 guest 上分开选择候选来源和旧页归还。[验收](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md)分别报告交接时间、快照大小、整图成本和后继时延。

## 从问题选择入口

在仓库根运行 [evaluation/run.sh](../run.sh)。`evaluation/run.sh help` 列出参数，所有批次和文件路径使用绝对路径。

| 目的 | 子命令 | 说明 |
| --- | --- | --- |
| 复算每组资源与时延 | `main-report OUTPUT_DIR BATCH [BATCH ...]` | [五类指标](../docs/README.md#每组的五类指标) · [主实验报表](../workloads/runner/main_report.py) |
| 核对输入、准备镜像 | `test`、`check`、`init`、`inputs`、`prepare`、`repeat`、`validate` | [EPCC 图](workloads/README.md#epcc-八任务运行图) · [十八张受控图](workloads/README.md#运行图) · [复用制备镜像](workloads/README.md#重复冷启动) · [构建与依赖](../setup/README.md) · [安装与开关](../../improvements/STATUS.md) |
| 核对实验机 KVM 能力 | `kvm-probe stock` 或 `kvm-probe patched` | [空 VM 探测](../setup/README.md#宿主-kvm-接口实验)，独立于回放 |
| 采样、冻结或重放整张图 | `rollout`、`sample`、`record`、`derive`、`freeze`、`view`、`replay` | [负载与采样](../workloads/README.md) · [执行器](../workloads/runner/README.md) |
| 分析保存和后继恢复 | `diagnose`、`ownership`、`lifecycle`、`late` | [短片段与页探针](../checkpoint/README.md) · [独立构建](../setup/README.md) |
| 测普通文件与 pmem | `file-build`、`file-io`、`file-pmem` | [合成输入、两路读者和独立计时](../checkpoint/files/README.md) |
| 比较同一片段的创建时间、内存和 I/O | `suite`、`report` | [定版后的成本对照](#定版后的成本对照) |
| 用私有回执复算 | `behavior`、`ownership-report`、`edges-report` 等 | [保存与交接](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接) · [文件生命周期和分叉共享](../checkpoint/README.md#离线复算) |

## 日常只运行一次离线检查

在仓库根执行以下命令。无需 sudo、VM、网络和模型凭据。

~~~bash
evaluation/run.sh test
~~~

默认仅跑六个用例，分别检查持久 Bash 存活、异常动作不执行、工具中断留证、八路前缀合并、试点登记和快照释放顺序。查看历史图集及四条片段的摘要时单独运行 `evaluation/run.sh check`。实际启动 VM 前另需核对构建与本地镜像。

修改某个模块时，用 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider 文件或目录` 选择相关检查。无需每次运行全部测试。

| 改动 | 按需选择 |
| --- | --- |
| 采样、冻结、反馈、DAX 或 RAM 链核验 | [workloads/tests](../workloads/tests) |
| 页归属、ZERO 与继承、冻结 I/O、统计配对 | [checkpoint/tests](../checkpoint/tests) |
| 宿主缓存、资源释放、网络隔离、持久 shell | [AgentSandboxBench/tests](../AgentSandboxBench/tests) |
| 核对特定批次的表格和分母 | [标准 KVM](../../improvements/standard-kvm/tests) · [五图](../../improvements/agent-rollout/tests) |

## 在实验机准备独立批次

以下短片段示例使用普通 `init` 的 C，需要定制宿主。复现五图时，上游 A 和标准 KVM 的 C 各用独立批次，后者显式传 `--standard-wake buffered --guest-expedited`。见[五图配置与回执](../../improvements/agent-rollout/results/ACCEPTANCE.md#复算五图)。

使用[已验证构建](../setup/README.md)和已锁定的本地 registry。下列命令共用一个 shell，批次参数用绝对路径。`init` 要求新目录。`prepare` 创建或核对本批镜像缓存，放在计时之外。已有冻结图回放不访问模型。若本机缺少输入，先看[输入准备](../workloads/README.md)。

~~~bash
run="$PWD/evaluation/run.sh"
batch="/data/idax-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch"
"$run" prepare "$batch" C django
~~~

## 开发时按问题选择最小对照

当前实现的短图是写回后交接。检查 RAM 去重时仅需下列 Django 对照。`diagnose` 依赖与实验 guest 同版的 `next_io.ko`。每个单元使用唯一目录，禁止复用失败目录。验证回退时才加 `django fault`。定位冻结时用 Ruff 的 `W` 和 `B`，组合时增加 `TB`。

~~~bash
"$run" diagnose "$batch" django W
"$run" diagnose "$batch" django T
"$run" report "$batch" "$batch/tables" --partial
~~~

部分报告用于诊断。检查 `targets.csv`、`pages.csv`、`next_io.csv` 和 `cuts.csv`。D 还需要新增原页身份、撤写、跨进程持有与免写回证据，当前工具不提供 D 开关。不要为开发中的每次修改重跑全表。

## 需要完整图时

`replay` 接受冻结图名或已脱敏图的绝对路径，指定 A / S / M / C。默认保留录制等待，`--cap` 设整组 GiB 上限。相同图和后端换参数时新建批次。单次结果位于 `$batch/replay/<图名>/<组>/result.json`，独立于短图套件。

~~~bash
"$run" prepare "$batch" ASM django
"$run" replay "$batch" django-patr M --cap 4
"$run" replay "$batch" django-patr C --cap 4
~~~

对[文件生命周期](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)的 Ruff 长图，准备 `AC ruff`。新冻结图先以 A 验证，再以 C 观测。仓库中已核验的图可直接复用 A 回执，只准备 C 和运行最后一行。

~~~bash
"$run" prepare "$batch" AC ruff
"$run" replay "$batch" ruff-patr-long A --wait recorded --cap 30.5
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-sources
~~~

`--trace-sources` 仅用于 C 诊断，与 `--reclaim` 互斥。每波 VM 退出后，在释放旧根之前保存只读索引副本，记录释放前后的已发布硬链接与分配量。私有输出放在回放目录的 `source-trace/`。不复制正文，不延长正文引用。索引读写和观测开销计入该次诊断，不能直接用于成本配对。

### 文件生命周期

已有[复算输入](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)时优先使用原批次。查同一保存点的文件与块关系时，在已有内核构建目录的机器上按[构建指引](../setup/README.md)准备探针。给所需任务准备独立的 C 批次，按需执行以下入口。

~~~bash
"$run" lifecycle "$batch" django
"$run" lifecycle "$batch" ruff
~~~

长图需将失效范围与文件代次对齐时，在独立批次用 `--trace-layout` 代替 `--trace-sources`。该选项包含索引跟踪，额外读取冻结的 ext4 位图和 inode 元数据，核查本批目录、打开文件及映射。仅支持 C，与缓存驱逐和采样互斥。不加载逐页 guest 探针。两种诊断均不得参与成本配对。

~~~bash
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-layout
~~~

### 分叉后的内容重叠

在新的常规批次上运行已冻结的两张图。仅用于 C 回放，不与其他追踪选项、`--reclaim` 或在线采样合用。

~~~bash
"$run" prepare "$batch" C ruff django
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-content
"$run" replay "$batch" django-patr C --wait recorded --cap 4 --trace-content
~~~

[内容诊断](../checkpoint/content.py)包含布局观测。每波 VM 退出后、释放旧根前，读取已封存的来源和文件有效尾部，页摘要只存于本批私有 `source-trace/`。它会读热后备并延长波间隔，不能用于计时、驻留或 I/O 成本对照。未保存的分支没有正文样本。见[结果与分母](../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

需要将同一次回放的保存页与写入进程、后继读及评分后驻留对应时，先[构建 writers 模块](../setup/README.md#已有构建时)，另开常规 `opt19-next` 批次。以下选项已包含内容诊断，与其他追踪、采样、驱逐和非 C 组互斥。

~~~bash
"$run" prepare "$batch" C ruff
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-writers
~~~

[写入诊断](../checkpoint/writers.py)另有 guest 事件环、冻结前扫描与宿主页表采样开销。只在原图已有剪枝终验且同父双保存的波次采集两轮页表。未保存路径只统计命令窗口内的成功写入和对旧版本的读。事件流、文件名末尾、进程与页表记录均限本批私有目录。见[写入归因与复算](../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

### 未保存的同父分支

用[独立构建](../setup/README.md#已有构建时)的 `branches.ko` 和新批次。以下沿用原图切点和等待，逐图运行，选择需要的图即可。

~~~bash
"$run" prepare "$batch" C django ruff
"$run" replay "$batch" django-patr C --wait recorded --cap 4 --trace-branches
"$run" replay "$batch" ruff-bpo C --wait recorded --cap 30.5 --trace-branches
"$run" replay "$batch" django-tvcache C --wait recorded --cap 2.25 --trace-branches
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-branches
~~~

仅用于常规 C 的离线回放，与采样、驱逐及其他追踪互斥。新选项保留封存根观测，在普通写与自然写回时分别记录有效字节摘要，按[事件格式](../checkpoint/probes/README.md)核对命令、写回和后续读。它不采样宿主页框，不增加保存、刷盘或等待。处理摘要会扰动执行与缓存，不能用于性能对照。私有事件和页摘要须留在仓库外。见[多图复算与边界](../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

## 定版后的成本对照

以下为历史 Django 和 Ruff 诊断套件。六任务的两轮复测使用[整轮脚本](../docs/replay.md#两轮回放)。

仅在需要重做定版对照时使用。`suite` 先检查六个诊断单元，锁定构建、参数、图和输入，再对 Django 与 Ruff 分别执行 A、M、C、W、TB。每格只采首份有效结果。以下从新批次开始，已完成的有效诊断不要重复执行。

~~~bash
"$run" prepare "$batch" ACM django ruff
for cell in django/W django/T django/fault ruff/W ruff/B ruff/TB; do
    "$run" diagnose "$batch" "${cell%/*}" "${cell#*/}" || break
done
"$run" suite "$batch"
"$run" report "$batch" "$batch/tables" --preserve-mounts
~~~

最后一条在删除运行目录前固化挂载证据。先核对反馈、构建、资源释放和回执，再清理本批临时文件。新结果写入 `improvements/<阶段>/results/`。已有数据按[复算说明](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)处理。

## 支持目录

- [setup](../setup/README.md) 管理实验构建和内核模块。[AgentSandboxBench](../AgentSandboxBench/README.md) 提供 VM 服务及宿主测量。[页探针](../checkpoint/probes/README.md) 随保存和恢复诊断维护。

[长程实验计划](../../improvements/standard-kvm/plans/README.md)和 [opt19 后续计划](../../improvements/standard-kvm/plans/NEXT_PLAN.md)已按原文归档。历史链接见[路径对照](../../improvements/REFERENCES.md#只读计划)，现行方法见[检查点诊断](../checkpoint/README.md#如何定位保存和恢复中的开销)与[主实验](../docs/README.md)。

## 版本回收

[实验安装](../setup/README.md#版本回收实验)仅用于 C。普通 `init` 仍走原安装。可选 `--versions off` 为同构建关闭组，`discard` 开启标准块释放，`defer` 在释放上允许推迟一次，`reuse` 在释放上允许复用已提交的同源搬迁。推迟和复用分开测。每组使用新的绝对路径，执行同一条回放命令。

~~~bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
mode=discard
batch="/data/idax-version-$mode-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch" --versions "$mode"
"$run" prepare "$batch" C ruff
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5
~~~

正式组只取设备计数和已发布文件的分配量。诊断另开批次，在最后一行加 `--trace-layout` 以核对冻结位图、迁移和同时驻留。两种整图索引诊断在实验构建上均附加原生写入与释放顺序，只有布局诊断能供[完整复算](../../improvements/standard-kvm/results/EVIDENCE.md#版本回收)。短片段另开 `discard` 批次，准备 `C ruff django`，运行上述两条 `lifecycle` 命令。独立 RAM 校验在计时后完成。核对回执与本批资源后清理运行层、准备缓存和复用目录。原回执和索引保留在私有目录。
