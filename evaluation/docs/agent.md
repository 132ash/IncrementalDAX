# EPCC 工具决策采样与八任务配对回放

[工作负载](../workloads/README.md) · [冻结图摘要](../workloads/graphs/agent/digests.csv) · [来源核账](../../improvements/rollouts/controlled/llm/results/sampling.csv) · [性能与局限](../../improvements/rollouts/controlled/llm/results/ACCEPTANCE.md)

本文复现早期受限工具的八任务实验。当前 [test1-e2e](../test1-e2e/README.md) 由模型自主选择命令，先用 [BPO](../test1-e2e/NEXT.md) 筛选工作负载，三图冻结后再按同栈三组执行。

## 轨迹的来源

本组测量 **真实 LLM 在固定搜索策略下通过受限工具进行决策** 的执行成本。每张图都在上游 AgentENV A 中独立采样。模型接收任务、工具参数范围、祖先参数、保留路径的工具输出和已有得分。每步返回一个 JSON 参数对象。[采样器](../archive/workloads/agent.py)在宿主验证参数并展开为固定工具命令，在当前 VM 中执行，保存真实返回值、候选得分和反馈摘要。模型看到的是每次祖先 TOOL 标准输出的前 1,400 个字符。模型不接触宿主目录、系统开关、性能结果或评测凭据。

研究者指定任务、阶段、分叉点、候选数、工具实现、评分和终验。模型选择数据布局、搜索参数、查看哪个源码片段或如何组合补丁条件。每个节点只做一次结构化决策。范围限定于这种决策空间，不外推到自主发现分叉点、自由编写 shell 脚本或在线解题成功率。仓库保留参数和生成的命令，模型响应原文、工具输出与服务日志留在仓库外或直接丢弃。

[逐次决策](../../improvements/rollouts/controlled/llm/results/decisions.csv)的 `provider_request_sha256` 来自服务响应 ID，`response_sha256` 来自规范化后的参数对象。公开文件足以核对请求去重、参数、命令、反馈摘要与两臂执行图之间的对应关系。逐字重建带 VM 反馈的提示、核对缓存键和重算完整账本均需要私有回执。

| 策略 | 采样和保存 | 如何解释 |
| --- | --- | --- |
| agent-bpo | 主干逐次保存四个版本，从每个版本恢复两路，共八路并发。候选分别按稳健和探索两种角色请求模型 | 两路可以选择同样参数。统计真实分歧数和重复数 |
| agent-tvcache | 三个快照槽，发布三个版本后到达四路，再发布一个版本后到达四路。按累计发布工具时间淘汰 | 调度器指定需要的版本，按真实发布命令和反馈形成的历史键恢复，向模型提供命中历史。20 个匹配步骤是固定请求结构的结果，不能作为模型自主命中率 |
| agent-patr | 四代，每代根据当前状态采样两路，执行评分。同分取首路，前三代保存优胜者，末代两路都终验 | 第二路额外看到第一路的提案参数并尝试不同方案。两个候选不能看到同代对方的执行结果。下一代只继承实际胜者的 VM、动作和反馈 |

每图 12 次模型决策，其中四次发布或源码查看、八次候选求解。冻结带有决策等待记录，正式回放只接受 `--wait zero`。模型请求可能并行，第二路提案也可能有额外调度等待。请求等待之和和整图墙钟各自报告。回放期间不访问 EPCC。

## 离线核对

在仓库根目录使用 Bash。只读图表和验收数据无需密钥。图查看器显示分叉、模型参数和选择结果，性能查看器按任务、策略和指标筛选原值和变化率。

~~~bash
run="$PWD/evaluation/run.sh"
"$run" test
"$run" check
out=$(mktemp -d)
"$run" view "$out/rollouts.html" --agent
/usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.view improvements/rollouts/controlled/llm/results "$out/replay-results.html" --agent
~~~

## 重新采样

仅在获得在线采样授权时运行本节。使用现有冻结图时直接跳到性能回放。检查[实验机环境和本地 registry](../setup/README.md)，EPCC_API_KEY 通过环境传给采样进程。[模型客户端](../workloads/common/sampling/agent_provider.py)使用独立宿主线程池，VM 断网。首选 GPT-6.1-sol 的 Responses 接口，服务不可用、模型名不符或无法解析 JSON 对象时，可在同一预算内尝试 GLM-5.3-Flash 的 Chat Completions 接口。已解析的决策若不符合工具字段和范围，采样直接失败。每图核对计价目录、倍率及返回模型名。每图最多 8 个在途请求，估算费用上限 4 美元、2,000 万 token。客户端预留费用，成功后按用量回执结算。无有效用量的请求保留预留值。应以服务商账单核定实际费用。

下列命令会产生在线费用。每个图名在同一 `upstream/costs` 保留独立账本。若已发生同图费用，须沿用原账本与探针预留，不要通过新建批次重置。授权范围、计价版本或模型发生变化时先核对剩余预算。采样环境按 A 的 2 vCPU、8 GiB，正式性能实验另用 1 vCPU、4 GiB。批次绝对路径须在工作区外。

~~~bash
set -euo pipefail
umask 077
run="$PWD/evaluation/run.sh"
base=$(mktemp -d /var/tmp/idax-agent-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
tasks=(c4 maven django xarray sqlite tokens hf retail)
up="$base/upstream"
mkdir -m 700 "$base/frozen"
sudo -n "$run" init "$up"
"${pin[@]}" "$run" prepare "$up" A "${tasks[@]}"
for pair in bpo/8 tvcache/4 patr/2; do
    strategy="agent-${pair%/*}"
    for task in "${tasks[@]}"; do
        "${pin[@]}" "$run" sample "$up" "$task" "$strategy" "${pair#*/}"
        "$run" freeze "$up/sample/$task-$strategy/graph.json" "$base/frozen"
    done
done
sudo -n "$run" catalog "$base/frozen" --agent
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.llm.scripts.provenance "$base" "$base/source-tables"
~~~

失败后检查模型、终验、命令反馈和资源释放。保留失败回执至 `upstream/failed/图名-序号/`，继续使用原图的账本。缺图、缺请求或清理异常时停止发布。[核账脚本](../../improvements/rollouts/controlled/llm/scripts/provenance.py)按父状态重建采样提示，验证 12 个独立请求、决策参数和费用。逐动作比对采样事件与真实反馈，再对原始图做一次脱敏冻结并与待发布图逐项比较。采样时的模型等待元数据与回放中的 WAIT 事件单独核验。发布整套图时保留原版依据，新图不得同旧结果混配。

## 性能回放

**本节只复现仓库已有的两轮 readahead 数据。** 另列的[五系统方案](README.md)拟采用相同冻结图、独立的逐组环境检查及 [main-report](../workloads/runner/main_report.py)。旧批次只在每轮前检查宿主平稳，未按五系统主实验运行。

以下步骤使用仓库发布版，独立于在线采样。先保证没有其他服务占用实验机。镜像制备、计时、反馈验证和内存积分沿用[配对方法](replay.md#指标与核账)。先完成所有镜像制备再开始整轮回放。磁盘空间不足时先保存采样证据，确认采样运行层与后备没有外部引用后释放它们。

~~~bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
base=$(mktemp -d /var/tmp/idax-pairs-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
cp IDAX_sandbox/build/standard-kvm-readahead/integrated/build-manifest.json "$base/manifest.json"
sudo -n "$run" init "$base/seed" --guest 1x4096 --standard-readahead buffered --guest-expedited
"${pin[@]}" "$run" prepare "$base/seed" SC c4 sqlite hf tokens retail maven django xarray
for round in r1 r2; do
    sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.llm.scripts.matrix "$base" "$round"
done
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.llm.scripts.matrix "$base" audit --out "$base/tables"
~~~

[矩阵调度器](../../improvements/rollouts/controlled/llm/scripts/matrix.py)固定两轮中每一对图的位置，只交换两臂顺序。每轮各有 12 对 S 先行、12 对 IDAX 先行。每轮开始前要求连续 20 个约 1 秒的平稳间隔，阈值同[受控实验](replay.md#两轮回放)。不在图间或图内插入等待。单图 cap 12 GiB，S 仅共享基础镜像，I 使用 `C --handoff indexed`。短源码查看若落入不足两个监控采样点，保留实际耗时，阶段 PSI 留空。代码任务在未保存叶节点才写补丁时，允许实际交接零页。

重复测量以冻结图为单位。对每指标先算同图同轮的 I/S 比值，再按任务、策略、六个数据任务、两个代码对照和全部八个任务分别求等权几何平均。图内 P95 用最近秩，对这组小样本等于最大值。两轮的每图百分比另列中位数。所有核验完成后保留私有回执与账本，释放本批制备和运行层，再离线复算比对。
