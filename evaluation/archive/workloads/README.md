# 历史工作负载和固定图集

[当前采样与回放](../../workloads/README.md) · [历史实验索引](../README.md)

## C4 双方案交付

[独立会话图](../../workloads/graphs/sessions/c4-delivery.json)沿用 C4 镜像。父代只查环境。两个独立 Codex 会话各自实现 `compress.py` 和 `decompress.py`，对完整输入生成分片。每份候选同时派生两个 VM，分别核对布局并生成全量 SHA-256 清单、原地恢复并核对所有文件名与内容。[验收代码](../../workloads/tasks/c4/c4_delivery.py)固定交付要求与拓扑，不分配算法或访问范围。

`evaluation/run.sh check` 核验图摘要和输入。按[复现步骤](../../../improvements/rollouts/sharing/delivery/results/ACCEPTANCE.md)准备 stream，独立批次分别用 `evaluation/run.sh replay "$batch" c4-delivery S --wait zero --cap 12` 和 `evaluation/run.sh replay "$batch" c4-delivery C --handoff indexed --wait zero --cap 12`。回放不调用模型。图在原有矩阵外，未注册为通用 record 策略。

## Log4j2 离线开发

[独立会话图](../../workloads/graphs/sessions/maven-offline-smoke.json)单列在原有矩阵之外。沿用 Maven 的 Log4j2 镜像，父代完整解包 JDK 与本地仓库，检查 Maven 与 Java 版本后保存并退出。两个独立的 Codex 会话各自从同一快照开始，交付从源码构建的离线日志测试脚本。要求 INFO 级别下只输出一行 `INFO order=42`，标准错误为空。两路均可使用工程与全部依赖，自行编写 shell 命令，包含失败、重试和核验。

`evaluation/run.sh check` 校验这张图的输入和摘要。使用按[本实验配置](../../../improvements/rollouts/sharing/refill/results/ACCEPTANCE.md)准备的 stream 批次，以 `evaluation/run.sh replay "$batch" maven-offline-smoke M --wait zero --cap 12` 回放。S、M 分别关闭和开启按需增量映射，两组都关闭主动交接。I 使用 `C --handoff indexed`。各组使用独立批次，正式计量及页级诊断见[验收与复现](../../../improvements/rollouts/sharing/refill/results/ACCEPTANCE.md)。没有记录推理等待，回放不会调用模型。

## 多分支探索

[GPT 多分支采样与回放](../../../improvements/rollouts/controlled/gpt/results/ACCEPTANCE.md)覆盖八个任务和下表三种策略。已完成同栈 S 与 IDAX 的两轮换序对照，见[96 组原值](../../../improvements/rollouts/controlled/gpt/results/runs.csv)、[48 对变化](../../../improvements/rollouts/controlled/gpt/results/pairs.csv)和[逐图汇总](../../../improvements/rollouts/controlled/gpt/results/summary.csv)。用 `evaluation/run.sh view /绝对路径/图.html --branch-gpt` 查看 [GPT 图](../../workloads/graphs/branch-gpt/digests.csv)。[采样表](../../../improvements/rollouts/controlled/gpt/results/sampling.csv)单独记录 `gpt-6.1-sol` 的轨迹与费用。在线采样显式指定 `--model gpt-6.1-sol`，全程禁用其他模型回退。短名回放仍读取原 Flash 图，GPT 回放须传完整图路径或在多分支矩阵中指定 `--branch-gpt`。

Flash 对照批次沿用八个任务，单独发布 [24 张 branch 图](../../workloads/graphs/branch/digests.csv)。[采样与运行](../../docs/branching.md)说明模型输入、算法空间、预算、离线合并和核验方法。图查看器用 `evaluation/run.sh view /绝对路径/图.html --branch`。同一个任务的三种采样单独计费、单独冻结。保留旧图及其回放基线。

| 策略 | 采样参数 | 搜索与回放 |
| --- | --- | --- |
| BPO | `branch-bpo 8` | 三个主干快照，完成主干后从每处派生两个多步后继，六路同时运行。8 是容量上限 |
| TVCache | `branch-tvcache 8` | 八个独立初态，首步固定，第二步独立选择，第三步分组，按实测得分再试不同方法。八条完整轨迹按实际动作和反馈离线合并 |
| PaTR | `branch-patr 4` | 四路四代，每代发布或查看一次、求解一次再评分。前三代取一条展开、两条继续、一条剪枝 |

[Flash 采样表](../../../improvements/rollouts/controlled/branching/results/sampling.csv)分别列出求解序列、忽略整数参数的方法序列、最终命令、实际产物和同分情况。性能见[单组原值](../../../improvements/rollouts/controlled/branching/results/runs.csv)、[逐图对照](../../../improvements/rollouts/controlled/branching/results/summary.csv)和[验收](../../../improvements/rollouts/controlled/branching/results/ACCEPTANCE.md)。两系统对照使用同一张 `branch-*` 图，早期 `agent-*` 图在下节。

[统一入口](../../README.md) · [运行环境](../../setup/README.md) · [采样与配对回放](../../docs/agent.md) · [图摘要](../../workloads/graphs/agent/digests.csv) · [逐图结果](../../../improvements/rollouts/controlled/llm/results/summary.csv) · [验收](../../../improvements/rollouts/controlled/llm/results/ACCEPTANCE.md)

## EPCC 八任务运行图

[五系统主实验](../../docs/README.md)使用本节 24 张冻结图。新实验提前制备，回放期间保持只读 registry 可用，每次整图检查宿主状态并执行 `--wait zero --cap 12`。以 `evaluation/run.sh main-report OUTPUT_DIR BATCH [BATCH ...]` 复算每组资源占用和时延。以往两轮测量与[逐组复核](../../../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md)分开呈现。

SQLite PATR 与 DistilBERT 三图另有[时延复核](../../../improvements/rollouts/runtime/stream/results/ACCEPTANCE.md)。使用同一套已采样参数与评分，按[构建说明](../../setup/README.md#交接页重读与大读预填)显式切换 guest。比较时两臂均须使用同一构建，单列结果。

每个链接对应一张在上游 AgentENV 的真实 VM 中独立采样的冻结图。本批通过 EPCC 调用 `gpt-6.1-sol`，共 [288 次工具决策](../../../improvements/rollouts/controlled/llm/results/decisions.csv)。模型根据祖先的参数、工具输出和已有得分选择当前动作的参数。工具实现、分叉点、分支数和评分规则由实验指定。这组图可衡量固定策略下的工具执行成本，无法反映模型自主规划分叉或自由编写补丁的能力。

| 任务 | 每个切点前的模型选择 | 后继选择与目标 | BPO | TVCache | PATR |
| --- | --- | --- | --- | --- | --- |
| C4 | 发布训练块与验证块，`layout` 决定合并或拆分索引 | `cap_mib` 8–32，平衡两个读者的累计验证集分片负载 | [图](../../workloads/graphs/agent/c4-agent-bpo.json) | [图](../../workloads/graphs/agent/c4-agent-tvcache.json) | [图](../../workloads/graphs/agent/c4-agent-patr.json) |
| SQLite | 发布两赛季比赛，`index` 选择按球员、按比赛建首发索引或不建 | `prior` 1–48，用首发数据估计球员状态，提高下一季胜平负预测命中数 | [图](../../workloads/graphs/agent/sqlite-agent-bpo.json) | [图](../../workloads/graphs/agent/sqlite-agent-tvcache.json) | [图](../../workloads/graphs/agent/sqlite-agent-patr.json) |
| DistilBERT | 导出权重，`layout` 选择行或列布局 | `clip_bp` 8500–10000，降低位置嵌入与查询投影的 INT8 重建误差 | [图](../../workloads/graphs/agent/hf-agent-bpo.json) | [图](../../workloads/graphs/agent/hf-agent-tvcache.json) | [图](../../workloads/graphs/agent/hf-agent-patr.json) |
| SFT 检索 | 建立 16 字节窗口指纹索引，`sort` 选择快排或归并排序 | `cutoff` 1–100，按千分比设定匹配阈值，区分同题和同域异题 | [图](../../workloads/graphs/agent/tokens-agent-bpo.json) | [图](../../workloads/graphs/agent/tokens-agent-tvcache.json) | [图](../../workloads/graphs/agent/tokens-agent-patr.json) |
| Retail | 导出数仓表与行索引，`order` 决定训练行正序或逆序 | `rows` 4–128，调节每表取样上限，减少留出行上的非空约束违例和取样成本 | [图](../../workloads/graphs/agent/retail-agent-bpo.json) | [图](../../workloads/graphs/agent/retail-agent-tvcache.json) | [图](../../workloads/graphs/agent/retail-agent-patr.json) |
| Maven | 发布 JDK 和依赖，`small_kib` 128–512 决定哪些文件进入小文件流 | `limit_kib` 512–8192，调整包大小上限，兼顾请求数与最大重传量 | [图](../../workloads/graphs/agent/maven-agent-bpo.json) | [图](../../workloads/graphs/agent/maven-agent-tvcache.json) | [图](../../workloads/graphs/agent/maven-agent-patr.json) |
| Django #16819 | `focus` 从本阶段两处源码中选择一处查看 | `model`、`index` 各选 `exact`、`fold` 或 `ignore` 匹配名称，检查增删索引迁移能否抵消 | [图](../../workloads/graphs/agent/django-agent-bpo.json) | [图](../../workloads/graphs/agent/django-agent-tvcache.json) | [图](../../workloads/graphs/agent/django-agent-patr.json) |
| Xarray #6992 | `focus` 从本阶段两处源码中选择一处查看 | `include` 选 `old`、`new` 或 `both`，`filter` 选 `none`、`remaining` 或 `dropped`，检查 `reset_index` 后的坐标和变量 | [图](../../workloads/graphs/agent/xarray-agent-bpo.json) | [图](../../workloads/graphs/agent/xarray-agent-tvcache.json) | [图](../../workloads/graphs/agent/xarray-agent-patr.json) |

前六项的[数据工具](tasks/agent.py)在四次发布中累积中间文件，后继重新打开其中的工作集。最后两项作为低写入对照。[代码工具](tasks/agent_code.py)在固定仓库版本上查看源码，每次从 `HEAD` 展开参数化补丁并运行本阶段及之前的行为检查。终验复查源码和检查结果是否一致，保留未通过的候选。例如 Django PATR 的八次候选累计通过 38/40 项检查。不能据此推断完整测试套件的通过率。

每图有四次发布或源码查看、八次候选求解，共 12 次 TOOL、1 次启动和 11 次恢复。[三种策略](../../docs/agent.md#轨迹的来源)沿用下方[六任务受控参照](#运行图)的波次和保存数。BPO 最后一波恢复八路，TVCache 分两批各恢复四路，PATR 四代各选两路中的胜者。TVCache 的 20 步前缀匹配由请求顺序决定。PATR 第二路能看到同代第一路提出的参数，但看不到其执行结果。模型可以重复提案。本批每种策略的 32 对同父候选中，参数不同的分别为 BPO 19 对、TVCache 18 对、PATR 32 对，详见[采样核账](../../../improvements/rollouts/controlled/llm/results/sampling.csv)。

### 查看、回放和采样

在仓库根目录运行以下离线命令。图查看器展示分叉、参数和选择结果，性能查看器可按任务、策略与指标筛选。均无需 VM 或密钥，输出文件须为尚不存在的绝对路径。

~~~bash
run="$PWD/evaluation/run.sh"
"$run" test
"$run" check
out=$(mktemp -d)
"$run" view "$out/rollouts.html" --agent
/usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.view improvements/rollouts/controlled/llm/results "$out/replay-results.html" --agent
~~~

[此前两轮性能回放](../../docs/agent.md#性能回放)使用 `任务-agent-策略` 图名，如 `c4-agent-bpo`。每台 VM 为 1 vCPU、4 GiB，每图使用 `--wait zero --cap 12`，两臂均开启基底按需预读。S 仅共享基础镜像的 DAX 映射，I 以 `C --handoff indexed` 增加增量共享、索引交接和定向归还。两轮固定图序并交换配对内的先后顺序。回放不请求模型。

仅在取得在线授权后按[重新采样](../../docs/agent.md#重新采样)操作。上游 A 采用 2 vCPU、8 GiB，依次使用 `sample`、`freeze` 和 `catalog … --agent`。单图费用估算上限为 4 美元，重试与换模型沿用同一账本。两臂必须回放同一份图。

## 运行图

**六任务受控参照** · [图摘要](../../workloads/graphs/explore/digests.csv) · [制备与回放](../../docs/replay.md) · [两轮对照](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md) · [更早的历史图集](#历史图集)

本节保留早期六任务主实验的录制和回放方式。图名含 `-explore-`，候选由程序指定，全程没有模型调用。六份固定镜像中的数据分四次生成中间文件。每个版本都有两种方案重新打开前几次发布积累的文件，只访问当前任务需要的部分。训练正文、大件依赖、全量明细等数据会留在磁盘上，分叉后的热点集中在另一部分。

| 任务与实现 | 分叉前发布 | 后继工作和选择依据 | BPO | TVCache | PATR |
| --- | --- | --- | --- | --- | --- |
| [C4](../../workloads/tasks/c4/explore.py) | 轮换 9,898 份文本的首行，按批输出训练块、验证块与索引 | 为累计验证集选择分片上限，按两位读者的负载均衡程度评分 | [图](../../workloads/graphs/explore/c4-explore-bpo.json) | [图](../../workloads/graphs/explore/c4-explore-tvcache.json) | [图](../../workloads/graphs/explore/c4-explore-patr.json) |
| [SQLite](../../workloads/tasks/sqlite/explore.py) | 每批两赛季的完整比赛归档、首发与净胜球明细 | 从首发记录估计球员状态，调整先验强度，比较下一季胜平负命中数 | [图](../../workloads/graphs/explore/sqlite-explore-bpo.json) | [图](../../workloads/graphs/explore/sqlite-explore-tvcache.json) | [图](../../workloads/graphs/explore/sqlite-explore-patr.json) |
| [DistilBERT](../../workloads/tasks/hf/explore.py) | 按推理布局分批导出 FP32 权重与索引 | 读取位置嵌入和各层查询投影，搜索 INT8 裁剪参数，以权重重建误差评分 | [图](../../workloads/graphs/explore/hf-explore-bpo.json) | [图](../../workloads/graphs/explore/hf-explore-tvcache.json) | [图](../../workloads/graphs/explore/hf-explore-patr.json) |
| [SFT 检索](../../workloads/tasks/tokens/explore.py) | 在 tokens 镜像上，每批为 250 个解答的正文建立连续 16 字节窗口索引 | 按参考答案查询累计索引并回查正文。比较同题与同域异题的区分准确率，调整重合阈值 | [图](../../workloads/graphs/explore/tokens-explore-bpo.json) | [图](../../workloads/graphs/explore/tokens-explore-tvcache.json) | [图](../../workloads/graphs/explore/tokens-explore-patr.json) |
| [Retail](../../workloads/tasks/retail/explore.py) | 按来源和数仓层次将 DuckDB 表导出为 NDJSON 与行索引 | 调整每表头部样本量以推断非空约束，统计尾部留出行上的违例与采样代价 | [图](../../workloads/graphs/explore/retail-explore-bpo.json) | [图](../../workloads/graphs/explore/retail-explore-tvcache.json) | [图](../../workloads/graphs/explore/retail-explore-patr.json) |
| [Maven](../../workloads/tasks/maven/explore.py) | 从 Log4j2 离线环境发布 JDK 和依赖镜像，分离大小文件 | 给不超过 256 KiB 的小文件打包，按请求数和最大重传字节数选包大小 | [图](../../workloads/graphs/explore/maven-explore-bpo.json) | [图](../../workloads/graphs/explore/maven-explore-tvcache.json) | [图](../../workloads/graphs/explore/maven-explore-patr.json) |

[调度和校验](explore.py)为每题保留相同的四次发布与八次候选求解，共 12 次 TOOL、1 次启动和 11 次恢复。下表数字只描述拓扑。评分、产物摘要、终验均实际执行并计入整图时间。图中的版本和候选从零编号，例如 `s2p1` 是第 3 个版本的第 2 种方案。

| 策略 | 各波并发路径数 | 保存次数 / 最大深度 | 选择和验证 |
| --- | --- | --- | --- |
| BPO | 1 1 1 1 8 | 4 / 4 | 依次保存四个版本，最后一波从每个版本恢复两路，全部终验 |
| TVCache | 1 1 1 4 1 4 | 4 / 4 | 三个快照槽。首批从前三个版本恢复四路，发布第四个版本时按累计工具时间淘汰最早的快照，次批从后三个版本恢复四路。两批共匹配 20 步历史前缀，其中第二批 13 步，全部终验 |
| PATR | 1 2 1 2 1 2 1 2 | 7 / 7 | 四代各评分两路，同分优先第一路。前三代每轮保留胜者及其参数，剪枝路径也要终验。最后两路都终验，共 8 次评分、5 次终验 |

TVCache 的命中指命令与反馈前缀匹配。第二批的更深快照仍含早期工作，即使第一个快照已淘汰，也无需重做开场工具。这些计数不能说明 DAX 命中或宿主页共享量。各题的实际读取覆盖率和资源收益需由回放与独立诊断给出。

### 主实验回放

完整流程见[六个任务的端到端配对回放](../../docs/replay.md)。先为 S 和 C 一次性制备全部镜像，待宿主平稳后，分两轮复用封存镜像并交换先后顺序。运行参数、指标口径和原始积分的区别见[指标与核账](../../docs/replay.md#指标与核账)。结果见[逐图汇总](../../../improvements/rollouts/runtime/readiness/results/summary.csv)和[验收](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md)。

只做离线检查和查看图时，在仓库根目录执行以下命令，无需 VM、模型或凭据。`view` 要求输出为尚不存在的绝对路径，悬停可查看父快照和实测评分。

~~~bash
run="$PWD/evaluation/run.sh"
"$run" test
"$run" check
out=$(mktemp -d)
"$run" view "$out/rollouts.html"
~~~

两臂同用 [`--standard-readahead buffered --guest-expedited`](../../setup/README.md#基础镜像按需预读)，每 VM 1 vCPU、4 GiB，整图上限 12 GiB。S 仅共享基础镜像的 DAX 映射，保留封层与 RAM 写时复制。I 用 C 加 `--handoff indexed`，启用增量 DAX、索引交接和定向归还。此前的[十八图首读实验](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)使用 `--standard-firstread`。复测该批或单独评估 [bulk](../../setup/README.md#仅保留批读优化的-guest) 时，需为相应构建重新制备。

### 重复冷启动

手动检查单图时，先完成[一次制备](../../docs/replay.md#一次制备)，沿用其中的 `run`、`base`、`pin` 和 `tasks`。以下示例先 S 后 I，再先 I 后 S。整轮脚本自行创建批次，无需提前执行这个示例。

~~~bash
for order in SC CS; do
    trial="$base/repeat-$order"
    sudo -n "$run" repeat "$base/seed" "$trial"
    for arm in "${order:0:1}" "${order:1:1}"; do
        opts=()
        if [[ $arm == C ]]; then opts=(--handoff indexed); fi
        "${pin[@]}" "$run" replay "$trial" sqlite-explore-bpo "$arm" --wait zero --cap 12 "${opts[@]}"
    done
done
~~~

新批次保留原构建、规格和镜像目录，使用独立的运行层、VM、cgroup 和结果目录。原始批次的 `prepared-caches` 在最后一轮结束前必须保留。两个批次使用同一挂载点。每次回放仍校验镜像身份、FLUSH 和计时前后备零驻留，禁止在复测批次内重新制备。更换构建、重启宿主或更换输入后重新初始化和制备。

`repeat` 本身不保证设备空闲。[制备后的首图](../../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#冷启动与工具长尾)可能受同盘写入影响。保留首图并标注顺序，分开报告制备和回放。图内不加等待、驱逐或额外预热。设备诊断与正式计时分开。

### 主实验录制与冻结

复用仓内图时可跳过此节。录制在上游 A 以原始 2 vCPU、8 GiB 运行。使用独立批次，不带 `--guest`。下例沿用上一节的 `run`、`base`、`pin` 和 `tasks`。重新录制的实际工具耗时会进入 TVCache 元数据，变化可能导致图摘要不同。

~~~bash
reference="$base/reference"
frozen="$base/frozen"
mkdir -m 700 "$frozen"
sudo -n "$run" init "$reference"
"${pin[@]}" "$run" prepare "$reference" A "${tasks[@]}"
for task in "${tasks[@]}"; do
    for strategy in explore-bpo explore-tvcache explore-patr; do
        "${pin[@]}" "$run" record "$reference" "$task" "$strategy"
        "$run" freeze "$reference/record/$task-$strategy/graph.json" "$frozen"
    done
done
"$run" catalog "$frozen"
~~~

`freeze` 去除原始反馈，保存可执行动作、返回状态、反馈摘要和输入。`catalog` 在十八图与六份输入全部核验后新建 `digests.csv`。两条命令都拒绝覆盖已有发布文件。复查新图时，将回放示例中的图名改为 `"$frozen/$graph.json"`。切勿把新录制图和仓内图的两臂混配。

SFT 检索使用固定的问题哈希校准子集，分数衡量样本检索效果，不能用来判定训练数据污染。Retail 保留 DuckDB 原始回执，仅在精确匹配发布命令、正常退出、输出未截断且紧随完整统计与摘要时，忽略终端进度条。

## 历史图集

[原摘要](../../workloads/graphs/digests.csv)保留不变。见[早期选型](../../docs/workloads.md#单轮选型)。下面的旧图名、预算和采样方式继续用于历史结果复现。原 C4、SQLite 和 HF 使用不同的生成与求解流程。

表中链接指向可执行的冻结图，数字为物理 TOOL 次数。用 `evaluation/run.sh view /绝对路径/legacy.html --legacy` 生成[离线查看器](view.py)，在浏览器按任务切换运行图。每列是一波并发路径，悬停在节点上可读父快照、命中和评分。评分、验证、产物摘要和缓存命中单独计数。预算是整组 cgroup 的 GiB 上限，每个 VM 配置 2 vCPU 和 8 GiB RAM。运行时显式传入预算。

| 任务 | BPO | TVCache | 多代选择 PATR | 预算 GiB |
| --- | --- | --- | --- | --- |
| Django #16819，索引迁移优化 | [django-bpo](../../workloads/graphs/django-bpo.json) 157 | [django-tvcache](../../workloads/graphs/django-tvcache.json) 136 | [django-patr](../../workloads/graphs/django-patr.json) 39 | 4，TVCache 用 2.25 |
| Xarray #6992，索引状态修复 | [xarray-bpo](../../workloads/graphs/xarray-bpo.json) 104 | [xarray-tvcache](../../workloads/graphs/xarray-tvcache.json) 104 | [xarray-patr](../../workloads/graphs/xarray-patr.json) 96 | 30.5 |
| Ruff #7882，f-string 误报 | [ruff-bpo](../../workloads/graphs/ruff-bpo.json) 90 | [ruff-tvcache](../../workloads/graphs/ruff-tvcache.json) 34 | [ruff-patr-long](../../workloads/graphs/ruff-patr-long.json) 44 | 30.5 |
| SQLite_494，球员评分修复 | [sqlite-bpo](../../workloads/graphs/sqlite-bpo.json) 6 | [sqlite-tvcache](../../workloads/graphs/sqlite-tvcache.json) 6 | [sqlite-patr](../../workloads/graphs/sqlite-patr.json) 7 | 12 |
| C4，文本重排与分片 | [c4-bpo](../../workloads/graphs/c4-bpo.json) 6 | [c4-tvcache](../../workloads/graphs/c4-tvcache.json) 6 | [c4-patr](../../workloads/graphs/c4-patr.json) 7 | 12 |
| DistilBERT，离线推理校准 | [hf-bpo](../../workloads/graphs/hf-bpo.json) 6 | [hf-tvcache](../../workloads/graphs/hf-tvcache.json) 6 | [hf-patr](../../workloads/graphs/hf-patr.json) 7 | 12 |

### 五张冻结图

原有 Django TVCache、Django PATR、Ruff BPO、Ruff PATR 长图和 Xarray BPO 沿用原始文件及摘要。复现这五张图的历史结果见[原批次说明](../../../improvements/agent-rollout/results/ACCEPTANCE.md#复算五图)。其余四张代码任务图由已有轨迹重新排程，另九张为在上游 AgentENV 中执行的受控工具流程。三类来源应分别标注。

- **Django** 保留低写入对照。TVCache 跨 4、8、8 三批复用两个开场动作，PATR 从四路起步，按迁移正反例和回归测试打分。[BPO](../../workloads/tasks/django/legacy.py) 从两张图恢复完整路径，在第 1、2、7 轮切分，保留 24 个终态，含原轨迹的失败。
- **Ruff** 从没有 `target/` 的仓库开始，先离线构建。BPO 在第 1、2、4、6 轮保存。PATR 长图按阶段得分至多保留两路，各扩展两路，要求添加回归用例。[TVCache](../../workloads/tasks/ruff/legacy.py) 在 Cargo 构建和复现 E251 后各保存一次，两批各两路。只有实际执行过阶段检查的路径运行这三条检查，避免其他路线继承额外的测试二进制。

### Xarray 6992

保留重基础镜像读取对照。[导入器](../../workloads/tasks/xarray/legacy.py) 校验[原始 17 段轨迹](../../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork)、行号和命令摘要，回放需要这份目录。BPO 于 `trace_index_state` 和 `core_verify` 后保存。TVCache 用两个槽，在 3、2、2 三批中匹配最长历史。PATR 将已有的 8 条 pytest 改记为 SCORE，首代保留一路扩展四路，再选两路继续。三图均保留原 104 条动作和七份终态 diff。三个探查命令仅接受已记录的成对退出码和反馈摘要。此处三张历史 Xarray 图限定 `--wait zero --cap 30.5`，新 `xarray-agent-*` 图使用 12 GiB。

### 三个受控任务

[录制器](record.py) 在分叉前从镜像中的原始输入生成工作文件。四条候选路径分别重新打开生成的文件。以下为文件逻辑大小，实际读页、RAM 继承和主机节省量需要分别测量。

| 任务 | 第一个切点 | 第二个切点 | 后继操作和验收 |
| --- | --- | --- | --- |
| [SQLite](../../workloads/tasks/sqlite/reference.py) | 以 VACUUM INTO 生成 309,588,992 字节的 WAL 模式数据库 | 核对两个复合键 | 尝试四种更新，包含两个有缺陷的条件。每路关联球员评级和 25,979 场比赛，统计 8 个赛季的首发与事件。阶段评分查三个哨兵值，终验核对报表摘要、库结构和 183,978 行 |
| [C4](../../workloads/tasks/c4/reference.py) | 轮换 9,898 个文件的首行，生成 817,461,269 字节的 `corpus.bin` 与索引 | 计算四种分片边界 | 四路只读映射整个语料，按 8、10、12、15 MiB 上限逐片哈希，输出字节区间目录。合规分片越少得分越高。终验顺序重读、重建文件并核对分片边界和摘要 |
| [HF](../../workloads/tasks/hf/reference.py) | 从本地 safetensors 导出 267,859,887 字节的 `classifier.pt` | 编码校准样本 | 各自以 `torch.load(mmap=True)` 映射权重，用 6、10、16、32 token 上限做 CPU 推理。只按实际访问的权重页讨论读取量。以八条校准样本打分，终验重新加载并检查四条留出请求 |

- **BPO** 在两个切点各保留一份快照。四路在同一波执行，偶数路径从第一处恢复，奇数路径从第二处恢复。需要计划或编码的路径如未继承则自行计算。
- **TVCache** 两批各两路，一个快照槽，按累计工具时长淘汰。第一路创建前缀，其余三路各命中两步，均从第二处恢复。命中计数描述缓存决策，不能据此认定文件页共享。
- **PATR** 第一个切点后启动四路，按实测整数得分取最高者，同分取最先出现者。剪枝路径仍终验。优胜者再保存，派生两条独立的变更报告、分片索引或预测汇总路径。两代候选合计五个终态。

## 输入准备

以下章节专用于历史图集。另见[EPCC 八任务回放](../../docs/agent.md#性能回放)和[六任务受控回放](#主实验回放)。在仓库根目录运行。离线检查无需 VM、联网或凭据。每个任务的镜像、工作目录、启动断言和环境由 [inputs.py](../../workloads/inputs.py) 与 `graphs/*.input.json` 锁定。

~~~bash
run="$PWD/evaluation/run.sh"
"$run" test
"$run" check
~~~

实机需要[指定构建](../../setup/README.md)、本地 registry 和工作区外有足够空间的新批次。示例采用本机的 CPU 和 NUMA 绑定。确保运行服务能遍历批次的父目录。下例的 `prepare` 在计时外核验并准备本批镜像。

~~~bash
base=$(mktemp -d /var/tmp/idax-rollouts-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
batch="$base/wake"
sudo -n "$run" init "$batch" --standard-wake buffered --guest-expedited
"${pin[@]}" "$run" prepare "$batch" SC c4
~~~

`inputs BATCH` 访问外部源并准备 Django 与 Ruff 的参考材料，`validate BATCH` 在 A 上验证这两个任务的原缺陷和参考修复。已有固定镜像时可直接回放。Xarray 和三个受控任务需预先提供本地 registry 中相同摘要的镜像，`inputs` 不构建这四份镜像。缺失或摘要不符时停止。

重建来源可在本仓库的历史提交 `9ff7608a` 核对。C4 与 HF 的锁文件和配方见该提交的 `evaluation/workloads/tools/prepare_hf_c4_images.py` 及相邻的工具锁。SQLite 使用 `evaluation/workloads/tasks/SQLite_494/assets.lock.json` 中的数据库和另行制备的本地模板镜像。原题的 Python 基底不含此模板。

## 运行方式

以同构建的 S 和 C 比较 C4 BPO。其他任务按表替换 `prepare` 的任务、图名和预算。重复同一张图同一臂需要新批次。

~~~bash
for arm in S C; do
    "${pin[@]}" "$run" replay "$batch" c4-bpo "$arm" --wait zero --cap 12
done
~~~

S 只对基础镜像启用 DAX，仍保留增量封层和父代 RAM 写时复制。M 额外启用增量 DAX，C 再启用保存时主动交接。本次标准 KVM 同构建对照限定为上述完整 wake 组合。需要 M 时在本批运行 `prepare "$batch" M c4`。上游 A 用普通 `init` 的另一批次并单独 `prepare`。普通 `init` 的 C 要求定制宿主。

按路径复查 `BATCH/replay/图名/臂/result.json`、反馈摘要、退出码、保存与释放、服务清理和整组内存上限。PASS 表示重放与冻结反馈一致，失败候选仍计入分母。相同图、预算和等待方式才能配对。零等待保留图中 WAIT 事件，执行器跳过模型等待。受控图没有模型调用。

### C4 四次发布实验

[受控变体](../../workloads/tasks/c4/c4_release.py)沿用 C4 的镜像、首行轮换和原始输入。将有序记录分四批，每批同时发布训练块与验证块，保存后父进程退出，保留四个根。最后一波每根派生两路，分别按 8、15 MiB 上限交付该根的累计验证集分片目录。训练块保留给后续训练，交付不读其正文。这个可选 BPO 实验只在批次外部冻结，不改十八张标准图。见[实验设计](../../docs/cache-reuse.md)和[配对结果](../../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md#缓存热度与归还)。

沿用上面的 `run`、`base` 和 `pin`。先用原规格的上游 A 录制一次，所有回放共用导出图。

~~~bash
ref="$base/reference"
sudo -n "$run" init "$ref"
"${pin[@]}" "$run" prepare "$ref" A c4
"${pin[@]}" "$run" record "$ref" c4 bpo-release
"$run" freeze "$ref/record/c4-bpo-release/graph.json" "$base/frozen"
graph="$base/frozen/c4-bpo-release.json"
~~~

下面两批交换顺序，比较 S 和显式定向归还的 C。每个回放 VM 为 1 vCPU、4096 MiB，整个 cgroup 仍为 12 GiB。省略 `--guest` 使用原图规格。该选项应置于构建参数前，仅供制备和回放，也接受用于边界检查的 `2x768`。保持图与反馈摘要，同时按实际规格另算执行输入摘要，跨规格单独报告。

~~~bash
for order in CS SC; do
    b="$base/release-$order"
    sudo -n "$run" init "$b" --guest 1x4096 --standard-wake buffered --guest-expedited
    "${pin[@]}" "$run" prepare "$b" SC c4
    for index in 0 1; do
        arm=${order:index:1}
        extra=()
        if [[ $arm == C ]]; then extra=(--handoff discard); fi
        "${pin[@]}" "$run" replay "$b" "$graph" "$arm" --wait zero --cap 12 "${extra[@]}"
    done
done
~~~

分开使用新批次。去掉 `--handoff discard` 测原 C，换成 `--handoff journal` 只开启写入登记，M 需先制备 M。两种 `--handoff` 都要求上述 wake 构建、C 回放，禁用主动驱逐与其他跟踪。另在新批次给 S 和相同的实验 C 都加 `--audit-release`，仅 S 在交付前用 `mincore` 观测普通文件页，两臂均在所有交付结束后核验末根训练与验证正文。诊断回执禁止进入成本表。全库对照将 `"$graph"` 换成 `c4-bpo`，不加诊断参数。

### 按写入索引交接

先[构建索引交接 guest](../../setup/README.md#索引交接-guest)。沿用上面的 `run`、`pin`、仓外 `base` 和已冻结的四次发布 `graph`。每个 C 配置独立建批，保持同一构建、制备输入、CPU、NUMA、guest、整图预算和等待策略。下表是[阶段验收](../../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md)的记号，回放位置参数仍用 C。

| 记号 | C 的附加参数 | 候选来源 | 定向归还 |
| --- | --- | --- | --- |
| C | 省略 | 原驻留页查询 | 关 |
| R | `--handoff resident-discard` | 原驻留页查询 | 开 |
| W | `--handoff journal` | 旧逐页登记与写回提示 | 关 |
| T | `--handoff discard` | 旧逐页登记与写回提示 | 开 |
| J | `--handoff indexed-only` | 本代写入位图 | 关 |
| I | `--handoff indexed` | 本代写入位图 | 开 |

~~~bash
b="$base/pair1"
sudo -n "$run" init "$b" --guest 1x4096 --standard-indexed buffered --guest-expedited
"${pin[@]}" "$run" prepare "$b" SC c4
"${pin[@]}" "$run" replay "$b" "$graph" C --wait zero --cap 12 --handoff indexed
"${pin[@]}" "$run" replay "$b" "$graph" S --wait zero --cap 12
~~~

第二批先 S 后 I。另建 `proof` 批次，两臂均加 `--audit-release` 复核末根全文，单列诊断。全库读对照用 `c4-bpo`。Ruff 长图省略 `--guest 1x4096`，制备 `SC ruff`，回放 `ruff-patr-long`，上限 `--cap 30.5`。旧 wake 仍接受 W 和 T。上述实验不与主动驱逐和来源跟踪混用。不要合计从同一根恢复的多个后继的累计计数。

## 如何采样

八任务使用[EPCC 工具决策采样](../../docs/agent.md#重新采样)，六任务受控参照直接在 A 上[录制与冻结](#主实验录制与冻结)。以下为历史图的采样和复现方式。

**复用已有轨迹。** 以下命令从原五图中的相关输入重建 Django BPO、Ruff TVCache 和 Xarray 的 TVCache、PATR，逐字节比对后写入新目录。无须启动 VM 或调用模型。

~~~bash
"$run" derive "$base/derived"
~~~

**录制受控任务。** 以 SQLite 为例。换为 `c4` 或 `hf` 可录制其余任务。命令只在 A 执行，`freeze` 去掉原始反馈，保留状态和摘要。重新录制的实测开销可能改变缓存元数据与图摘要。

~~~bash
a="$base/upstream"
sudo -n "$run" init "$a"
"${pin[@]}" "$run" prepare "$a" A sqlite
for strategy in bpo tvcache patr; do
    "${pin[@]}" "$run" record "$a" sqlite "$strategy"
    "$run" freeze "$a/record/sqlite-$strategy/graph.json" "$base/frozen"
done
"${pin[@]}" "$run" replay "$a" "$base/frozen/sqlite-patr.json" A --wait zero --cap 12
~~~

**新采 Django 或 Ruff。** 在线采样须单独授权，`EPCC_API_KEY` 仅由环境传递。仅 `sample` 向服务发送任务与反馈。[请求与预算](../../workloads/common/sampling/model_client.py)按[本地模型与单价](../../workloads/common/sampling/epcc.json)预留每图 4 美元、2,000 万 token 和 8 个在途请求。这个金额是客户端估算上限。采样前应在 EPCC 核对当前模型、接口、缓存倍率、输出单价和计费组，按实际单价更新配置。同一图换模型重试也要扣掉已发生的费用，不能重新获得一份预算。当前客户端使用 Responses，换模型时核对响应模型名和工具调用协议。以下示例需要已初始化的上游批次。原配置另有 Django TVCache 8、Ruff BPO 8 和 Ruff PATR 长图 4。

~~~bash
"${pin[@]}" "$run" prepare "$a" A django
"${pin[@]}" "$run" sample "$a" django patr 4
"$run" freeze "$a/sample/django-patr/graph.json" "$base/frozen"
"${pin[@]}" "$run" replay "$a" "$base/frozen/django-patr.json" A --wait zero --cap 4
~~~

检查模型服务错误、分叉覆盖、候选成败和反馈一致性后再决定是否采用新图。线上异常导致的残缺轨迹不能替换现有冻结图。私有回执、原始输出和镜像均留在工作区外。
