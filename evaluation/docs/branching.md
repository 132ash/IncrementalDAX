# 八个任务的多分支 EPCC 采样与配对回放

本文复现历史受控 GPT 和 Flash 批次。固定步骤和分组提示也会制造共享前缀，详见[受控批次的解释边界](../../improvements/rollouts/controlled/gpt/README.md)。当前 [test1-e2e](../test1-e2e/README.md) 按真实操作和反馈构图，分别记录自然共享和受控派生。

[任务](../workloads/README.md) · [GPT 图清单](../workloads/graphs/branch-gpt/digests.csv) · [采样核账](../../improvements/rollouts/controlled/gpt/results/sampling.csv) · [单组原值](../../improvements/rollouts/controlled/gpt/results/runs.csv) · [逐图配对](../../improvements/rollouts/controlled/gpt/results/pairs.csv) · [汇总](../../improvements/rollouts/controlled/gpt/results/summary.csv) · [验收](../../improvements/rollouts/controlled/gpt/results/ACCEPTANCE.md)

两批回放均比较 TrEnv-X 的**同栈基础镜像共享代理 S** 和 **IDAX I**。I 的运行命令为 C 加 `--handoff indexed`。每个任务有三张独立采样的图。两系统重放同一张图，比较的单位是任务、策略、轮次都相同的一对。三种策略的工作量、搜索预算和保存次数不同，跨策略比较总耗时无法分离任务量与调度的影响。[早期 EPCC 图](agent.md)另存为 `agent-*`，旧结果保持原口径。

## 两批输入

| 采样批次 | 图与记录 | 查看参数 | 状态 |
| --- | --- | --- | --- |
| GPT | [24 张图](../workloads/graphs/branch-gpt/digests.csv) · [核账](../../improvements/rollouts/controlled/gpt/results/sampling.csv) · [验收](../../improvements/rollouts/controlled/gpt/results/ACCEPTANCE.md) | `--branch-gpt` | `gpt-6.1-sol`，已完成[两轮换序](../../improvements/rollouts/controlled/gpt/results/pairs.csv) |
| Flash | [24 张图](../workloads/graphs/branch/digests.csv) · [核账](../../improvements/rollouts/controlled/branching/results/sampling.csv) · [验收](../../improvements/rollouts/controlled/branching/results/ACCEPTANCE.md) | `--branch` | `deepseek-v4-flash`，已完成两系统两轮换序 |

两批使用同一组任务与分支预算，各自独立进行真实模型推理和 VM 执行。按图摘要识别样本。两批分别汇总。Flash 的[原值](../../improvements/rollouts/controlled/branching/results/runs.csv)、[配对](../../improvements/rollouts/controlled/branching/results/pairs.csv)及[汇总](../../improvements/rollouts/controlled/branching/results/summary.csv)保留原口径。短名沿用 Flash 目录，回放 GPT 单图应传入完整路径，例如 `"$PWD/evaluation/workloads/graphs/branch-gpt/c4-branch-tvcache.json"`。

### 最新 GPT 回放结果

48 对的总内存峰值下降 14.66%，宿主页缓存采样峰值下降 19.84%，工具均值下降 5.19%，保存均值下降 12.93%，恢复均值下降 2.34%，整图时间下降 4.75%。六个数据任务 36 对峰值全部下降，两个代码对照 12 对中有 6 对下降。工具 p95 有 8 对回退超过 5%。见[验收与长尾分解](../../improvements/rollouts/controlled/gpt/results/ACCEPTANCE.md#配对回放结果)。GPT 每图仅有一次成功采样和两轮同机回放，不能把两批之间的变化单独归因于模型。

## 决策和共享的来源

模型只看到任务、允许的工具参数、自己这条路径的参数与每次工具标准输出前 1,400 个字符，以及已经产生的过程分。发布、求解和检查均在真实 VM 中执行。工具为白名单内的 Python 模板。研究者给定算法空间、分支预算、过程打分、检查和部分探索范围，EPCC 选择参数。模型可以在未限制的后续回合保留或改变已有选择。允许不同路径最终收敛。图中每个 `turns` 项都对应一次实际工具调用，只有带 `inference` 的项计为模型决策。

数据任务分四批发布，每次求解都消费截至当前的已发布数据。算法选择会改变实际计算、写出的方案或预测。代码任务以查看源文件代替发布，工作树随父沙箱继承。每个新补丁基于固定的 HEAD 重建，模型可以根据上轮测试修订条件。失败假设保留。终验通过表示结果可验证、重放与反馈一致，解题效果另看实际探针。

| 任务 | 数据布局或源码探索 | 首次探索可选的不同方案 |
| --- | --- | --- |
| C4 | 合并或拆分训练和验证索引 | 正向、反向、均衡和递归二分切包，选择传输上限 |
| Maven | 小文件归档阈值 | 四种连续切包方式，选择请求大小 |
| Retail | 正序或逆序训练行 | 首部、等距、两端或渐进抽样，选择行预算 |
| SQLite | 先发阵容索引 | 净胜球、胜负符号、截断净胜球或主场校正，选择先验强度 |
| DistilBERT（hf） | 矩阵按行或转置存储 | 按行、列、张量或 16 行一组校准，选择截断比例 |
| Tokens | 快速排序或归并排序 | 16 字节窗口的不同步长，选择判定阈值 |
| Django | 迁移操作与优化器源码 | 模型和索引名分别按字面、忽略大小写或不检查 |
| Xarray | reset_index 及坐标处理源码 | 三种初始坐标集合与三种过滤规则的组合 |

[调度和提示](../archive/workloads/branching.py)在第一次并行探索时把数据算法或补丁组合分成互斥子集，避免同父候选重复。数据任务仍有整数参数可选。C4 首试提示倾向于 8–18 MiB 以覆盖多包传输，允许完整 8–32 MiB 范围。各分支不读取兄弟分支的提案或成绩。选择阶段按分数决定谁继续。独立模型决策、受引导的公共前缀和可重放的工具历史支持对沙箱执行成本的研究。不要据此估计无约束 agent 自然重复的概率、在线策略命中率或开放式代码修复的成功率。

六个数据任务各有四类算法。TVCache 每组的首次四路试解和 PaTR 首代的四路试解中，每路分到一种算法，模型选择该算法的数值参数。其余步骤按各自候选范围选择。代码任务有九种补丁组合，四路试解时每路有多个选项。

## 三种策略

**BPO 式多切点。** 预先约定在第 2、3、4 批发布或源码查看之后、该阶段求解之前各保存一次。主干先走到终局。随后从每个保存点独立采样两条后继，共六条，均执行至第四阶段。从同一切点出发的主干和两条后继分别使用三个探索子集。最后一个切点仍有试解、打分和修订。各片段执行完即退出父 VM，保留必要的快照。恢复主干也算一次 FORK。这里没有按模型熵选点或训练策略。

**TVCache 离线前缀合并。** 在 A 上分别启动八个干净的 VM。每一路完整采样七次 TOOL，前缀阶段也实际重复运行。每路有五次真实 EPCC 决策和两次引导，每图共 40 次有效模型决策和 16 次固定动作。

1. 第一次发布或查看固定为相同配置。第二次由各自的模型在两项菜单中独立选择。第三次按两个研究者指定的布局或查看方向各分四路。模型无法读取其他路径的选择。
2. 第三批数据就绪后，每组四路先在互斥的求解范围内试解。模型看到实际分数后，必须在同一状态上再试一种不同方法。两组的对照候选集合不相交，排除前一种算法或补丁，每路都能改变真实方案。数据任务仍由模型选择阈值。代码任务由模型选择列出的补丁组合，核验时从标签重建具体条件。
3. 根据两种试解的结果自行选择最后一批的布局或查看方向，再决定最终算法和参数或补丁，允许保留、修订或收敛。两次试解的差异由探索规则保证，最终选择的差异来自模型。
4. 八条轨迹都结束后才[构建前缀树](../workloads/common/graphs/trie.py)。键包括完整命令、超时、输入、动作类型、退出状态和反馈摘要，忽略模型等待。同一父状态之下才共用边，分歧后的相同命令各自执行。只在实际分叉处保存，连续单链在同一 VM 执行。末端保留逻辑重数。展开物理路径后再折叠，必须得到相同图。公开图的 `traces` 标明每个物理片段服务哪些原始路径。波宽包含中途已到达终局的节点，末波宽度可以小于八。

每图有 56 次逻辑 TOOL。两批均合并为每图 36–39 次实际调用，GPT 共 293 次，Flash 共 304 次。复用来自第一步的固定共用、第二步各模型在菜单中做出相同选择和第三步按组引导产生的重复。这里没有容量、淘汰或在线到达，不将合并比例当作在线缓存命中率。[试采对照](../../improvements/rollouts/controlled/branching/results/pilot.csv)采用三个固定步骤和单次试解，在部分任务上仅改变发布布局就能得到不同完整路径。正式比较统一增加了对照试解和前缀决策。试采回执保留，未纳入正式配对。

**PaTR 式多代选择。** 四条路径独立起步。每代有一次发布或查看、一次求解和一次过程打分。前 3 代按实际分数从高到低排序，同分按当前波次的原序排。首位展开两条候选，中间两位各继续一条，末位剪枝。每代维持四路，末代全部终验。首次四路以及每次一分为二时分配探索子集。两条续跑路径也通过保存和恢复前进，保留同一父级的执行状态。三个被剪枝的候选也做产物和终验检查，统计完整路径时只算四个末代终局。这是短程、固定并发预算的过程分实验。

## 查看、复算和重采样

在仓库根目录使用 Bash。图查看器包含各物理节点、逻辑路径到节点的映射、过程分和模型选择。下列命令没有在线费用。

~~~bash
run="$PWD/evaluation/run.sh"
out=$(mktemp -d)
"$run" test
"$run" check
"$run" view "$out/gpt.html" --branch-gpt
"$run" view "$out/branches.html" --branch
/usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.view improvements/rollouts/controlled/gpt/results "$out/gpt-results.html" --branch-gpt
/usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.view improvements/rollouts/controlled/branching/results "$out/flash-results.html"
~~~

仅在授权在线采样时运行下一段。示例选择 GPT。复现 Flash 采样时去掉 `--model gpt-6.1-sol`，用 `--branch` 建清单。两个批次各用独立目录。按[准备说明](../setup/README.md)启用本机只读镜像服务并准备 A。保持批次目录和账本私有。每图 4 美元和 2,000 万 token 的上限覆盖该图所有尝试。价格目录不符时停止。连接失败会在预算内重新预扣，无法核实用量的请求保留全额预扣。采样结果冻结前要检查实际响应模型、结构化参数、评分和父路径反馈。服务密钥只传给采样进程。采样 VM 为 2 vCPU、8 GiB，模型客户端在宿主独立线程池，VM 禁止外网。

~~~bash
set -euo pipefail
umask 077
run="$PWD/evaluation/run.sh"
B=$(mktemp -d /var/tmp/idax-branch-XXXXXXXX)
chmod 711 "$B"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
tasks=(c4 retail django sqlite hf tokens maven xarray)
mkdir -m 700 "$B/frozen"
sudo -n "$run" init "$B/upstream"
"${pin[@]}" "$run" prepare "$B/upstream" A "${tasks[@]}"
for task in "${tasks[@]}"; do
    for pair in tvcache/8 bpo/8 patr/4; do
        policy="branch-${pair%/*}"
        "${pin[@]}" "$run" sample "$B/upstream" "$task" "$policy" "${pair#*/}" --model gpt-6.1-sol
        "$run" freeze "$B/upstream/sample/$task-$policy/graph.json" "$B/frozen"
    done
done
sudo -n "$run" catalog "$B/frozen" --branch-gpt
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.provenance "$B" "$B/source-tables"
~~~

GPT 通过 Responses 接口请求 `gpt-6.1-sol`，核对同名响应、结构化参数、完成状态和用量。四个并发连接，禁止回退到别的模型。C4 BPO 的独立探测已在该图账本中预扣，常规重采样无需重复探测。

Flash 批次的 EPCC 请求名为 `deepseek-v4-flash`，回执必须明确返回 `deepseek-flash`，采用 Chat Completions、关闭思考、四个并发连接。这里分别记录服务请求名与返回名，无法从回执确认具体模型权重。依据服务目录按全天最高倍率 2 预扣并估算用量。账本内 `usage_usd` 包括失败尝试中有用量回执的请求，`held_usd` 为未核实回执的预留，`estimated_usd` 还包括 C4 BPO 的探针预留。实际支出以服务账单为准。正式图和试采图共用同一图名的累计账本。

失败后先核验资源清理和失败原因，再将失败回执保留在 `upstream/failed/图名-序号`。同图重试沿用 `upstream/costs`。核账逐一重建提示、比对实际请求和 VM 反馈、重算预留、核对失败和成功回执，并将原始图重新冻结比对。公共版本保留参数、模型用量和摘要，原始反馈与完整账本留在私有批次中。新图用独立目录，禁止覆盖已有冻结图。

## 重放指定批次的 24 张图

镜像先于计时制备，两个系统共用同一组封存镜像文件，分别验证安装与启动。保持本地 registry 可用。宿主设置见[实验环境](../setup/README.md)，当前构建见[开关清单](../../improvements/STATUS.md)。以下重放无需模型或采样目录。示例回放 GPT 批次。复现 Flash 时在新计时目录中去掉 `matrix` 的 `--branch-gpt`，执行与复算命令沿用同一选择。两批共用图名，禁止在同一计时目录切换样本。

~~~bash
set -euo pipefail
umask 077
run="$PWD/evaluation/run.sh"
B=$(mktemp -d /var/tmp/idax-pairs-XXXXXXXX)
chmod 711 "$B"
cp IDAX_sandbox/build/standard-kvm-stream/integrated/build-manifest.json "$B/manifest.json"
sudo -n "$run" init "$B/seed" --guest 1x4096 --standard-stream buffered --guest-expedited
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 /usr/bin/python3 -EB \
    -m evaluation.setup.experiment.prepare "$B/seed" c4 retail django sqlite hf tokens maven xarray
matrix=(sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.matrix "$B" --branch-gpt)
"${matrix[@]}" run --round r1 --tasks c4
"${matrix[@]}" run --round r1 --tasks retail django
"${matrix[@]}" run --round r1
"${matrix[@]}" run --round r2
"${matrix[@]}" report --round r1 r2 --output "$B/results"
~~~

[运行入口](../../improvements/rollouts/controlled/branching/scripts/matrix.py)每组新建独立批次，执行前连续 20 个一秒区间满足既有宿主门槛，逐次核验镜像后备零驻留。没有全局清缓存、组内预热或人为等待。每 VM 1 vCPU、4 GiB，整组 cgroup 上限 12 GiB，无交换。使用 `--wait zero`。两轮对调每张图的系统顺序。部分执行后继续执行会重新核验并跳过已有成功组。只有未进入工具执行的启动失败可在确认清理后用 `--retry-startup`，保留原失败。报告目录必须不存在。

* `runs.csv` 给出单组峰值、按同一窗口积分的均值和 GiB·s、工具与 C/R 的次数和分布、恢复至首个工具反馈、整图时延。总内存峰值 `peak_gib` 取整组 cgroup 生命周期内的 `memory.peak`。检查 `peak_ambiguous` 和图内采样峰值 `sampled_peak_gib`，避免把无法定位的高水位归因于某条操作。page cache 按图内每个采样点的宿主 cgroup `file − shmem` 估算，含文件支持的 RAM。采样目标间隔 100 ms，可能漏掉短峰值。两类峰值未必同步出现。
* 只将 TOOL 计入工具时延。C/R 使用完整 SNAPSHOT 与 FORK 事件。父虚机退出发生在保存之后，单独计入 RETIRE。恢复至第一个工具返回另列。整图从进入回放计时，到确认虚机和快照已释放并完成图结构校验为止，包含输入核对、创建、恢复、工具、独立评分、终验、父虚机退出与快照释放。后续 RAM 与 DAX 审计在计时窗外。采样时在同波决策结束后统一终验，回放时完成路径可立即终验，剪枝检查保留评分屏障。两系统采用完全相同的物理调度。排除模型服务、离线编图、镜像制备与组前环境检查。
* `pairs.csv` 给出每对的 `100 × (I / S − 1)`，负数表示 IDAX 占用或耗时较低。`summary.csv` 按图、任务、策略和任务组汇总配对比值的几何平均，每对等权。不要把并发工具时间相加作为整图墙钟。

## 从 GPT 回执复算逐代开销

需有本批私有 `result.json` 和宿主监控文件。先按上文完成矩阵复算，再执行[逐代分解](../../improvements/rollouts/controlled/gpt/scripts/patr.py)。程序按摘要核对六个数据任务的 PaTR 输入和每组回执，给出每代发布与求解的四路均值、最大值，以及四路发布重叠区间内部的 I/O、CPU 等待和 CPU 累计时间。监控点不足两条时等待统计留空。

~~~bash
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.gpt.scripts.patr \
    "$B" "$B/results/runs.csv" "$B/results/patr-tools.csv"
~~~

本次 Maven PaTR 两轮时延方向相反，另用独立目录和新制备的同版本镜像做两对补测。以下命令从仓库根目录执行，要求使用上文的宿主与 registry 环境。补测不进入正式 48 对。

~~~bash
set -euo pipefail
umask 077
Q=$(mktemp -d /var/tmp/idax-maven-check-XXXXXXXX)
chmod 711 "$Q"
cp IDAX_sandbox/build/standard-kvm-stream/integrated/build-manifest.json "$Q/manifest.json"
sudo -n evaluation/run.sh init "$Q/seed" --guest 1x4096 --standard-stream buffered --guest-expedited
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 /usr/bin/python3 -EB \
    -m evaluation.setup.experiment.prepare "$Q/seed" maven
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.matrix "$Q" --branch-gpt \
    run --round r1 r2 --tasks maven --strategies patr --output "$Q/report"
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.controlled.gpt.scripts.patr \
    "$Q" "$Q/report/runs.csv" "$Q/report/patr-tools.csv" --tasks maven
~~~

已有回执仅需将矩阵命令的 `run` 换成 `report`，另选不存在的输出目录。公开数据见[四组原值](../../improvements/rollouts/controlled/gpt/results/recheck/runs.csv)和[逐代分解](../../improvements/rollouts/controlled/gpt/results/recheck/patr-tools.csv)。
