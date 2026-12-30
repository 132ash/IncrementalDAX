# DistilBERT 与 SQLite PATR 工具时延复核

2026-12-27 · [受控参照](../../readiness/results/ACCEPTANCE.md) · [EPCC 原始结果](../../../controlled/llm/results/ACCEPTANCE.md) · [在线决策](../../../controlled/llm/results/decisions.csv) · [配对口径](../../../../../evaluation/docs/agent.md) · [五组比较](comparison.csv)

**SQLite PATR 的重复提示问题已修正。DistilBERT 的长尾仍可复现。** 保留 stream 供后续同构建验证。demand 在 DistilBERT 上让两侧的绝对耗时都增加，仅保留为负面对照。两项都需显式选择，常规安装和已发布的八任务结果不变。

## 问题和标准

解释模型选参图与受控图的差异，压低重复出现的读开销。选取 SQLite PATR 和 DistilBERT 的 PATR、BPO、TVCache。沿用同一份冻结命令、输入、分叉、评分和反馈，比较原版及修改版在同一只读后备上的直接时延和相对 S 的变化。核对每一轮的原值、候选均值、创建时间、峰值和整图，防止把 S 变慢误判成 I 提速。只验证回放，不重新采样。无预设加速百分比。

## 历史差异

- SQLite 的[受控工具](../../../../../evaluation/workloads/tasks/sqlite/explore.py)不建索引。[模型选参](../../../../../evaluation/archive/workloads/tasks/agent.py)后 PATR 四次发布都建立 `starts(player)`，BPO 和 TVCache 仅第一代选它，后三次选 `game`。原受控 PATR 两轮工具均值变化 +0.41%，候选 −0.67%。EPCC 图变成 +5.74% 和 +16.06%。两臂的绝对执行时间都有变化。I 的 op 5 读取提示从每图平均 556 次增至 63,405 次，累计范围约 3.8 GiB。提示次数含终验，范围可重复，均不能直接解释为设备读次数或净读取字节。
- DistilBERT 的受控图固定行布局。EPCC 的 BPO 和 TVCache 在第 2–4 次发布改用列布局，PATR 在第 3 次改用列布局，候选的裁剪参数也不同。两批工具均值从 S/I 353.12/347.70 ms 变为 307.08/328.48 ms。两臂绝对均值都下降，S 降得更多，配对变化从 −1.53% 变为 +6.97%。旧 BPO 的 S 第二次发布曾达 0.807/1.495 秒，新图同项为 0.422/0.427 秒。新图在尚无交接的第一次发布就有明显差异。不能把两个历史批次之差当作算法改动的净影响。

## 修改与条件

1. [stream](../../../../../idaxfs/linux/idax/standard-kvm/stream.patch) 只在对齐的单页读确实命中已安装的完整交接页时跳过重复解析。沿用已有 xarray 锁、来源、绑定、代次与 EOF 检查，后续 filemap 仍重新获取并验证条目。遇到空洞、私有页、跨页读、尾部和不兼容配置仍走原路径。原来的顺序预测器看到两个相邻整页便开始预测 16 页。在交接来源的对齐 4 KiB 单页路径上，回访已读页现会重置预测，只有新读页能推进。大读与映射沿用原策略。S 的基底单页读可能多做一次 xarray 检查，无法命中交接快路径。读过的位图不代表宿主仍驻留，预测失准仍可正常缺页。代价是继承了读位的后继可能错过顺序预读。
2. [demand](../../../../../idaxfs/linux/idax/standard-kvm/demand.patch) 在 stream 上只改普通未交接来源的大读。已知读取范围经现有边界与连续性检查后，超过 16 页的读提示改走现有 op 5，触发文件建议和 KVM 预填，最多 512 页。小请求、映射和交接大读逻辑保持原样。新增提示局限于已核验的请求页。按页取整和宿主按需预读仍可能带入未使用字节。代价是同步准备可能等待存储，并消耗更多预填工作。
3. [镜像制备](../../../../../evaluation/setup/experiment/prepare.py)中，同一任务的三个构建、两臂各自执行启动、持久 FLUSH 核验并使用独立配置、私有 JSON、密钥和运行层。仅复用同一组封存的只读数据 inode。按相对路径、设备、inode、大小及修改时间逐文件核对，归一化目录后再核对元数据。每图只在计时前对注册后备核验零驻留。历史批次分别制备各臂，无法据此断定物理布局是当时差异的唯一原因。
4. 与 EPCC 正式回放相同，标准 KVM、基底按需预读、1 vCPU、4096 MiB、整图上限 12 GiB、无组内 swap、零模型等待、自然 guest 缓存，NUMA 0、偶数 CPU 8–54。S 仅共享基础镜像并保留 RAM 继承，I 为 `C --handoff indexed`。每轮开始前要求连续 20 个平稳间隔。各图内不额外等待、清缓存或预热。核验构建清单、内核、运行时开关、文件身份、隔离、恢复、父退出、反馈、计数、终验与资源释放。
5. [调度与复算](../scripts/matrix.py)中 `ref` 是原 readahead，`new` 是 stream，前四轮按 ref、新、新、ref 排列。随后新增 demand 两轮，单独列出，时间位置与前两构建不对称。每个构建内保持相同图序、两轮交换每对中 S/I 的先后。单独的设备与线程栈诊断不入计时表。受控、EPCC 历史行取自各自已发布的原值。时间及内存以配对比值的几何平均计，提示数和首阶段诊断量取算术平均。两轮只用于观察方向。

## 同后备文件的成本对照

四张图、每图每构建两对，[48 次回放](runs.csv)全部通过，未触发内存上限。每图有四次发布和八个候选工具。工具列报告 12 次耗时的均值，评分、终验等仍计入整图。两臂均使用表中构建。百分比为 I 相对 S 的变化，负值表示 I 较小。[每轮配对](pairs.csv) · [逐发布耗时](phases.csv) · [制备](preparation.csv) · [宿主状态](host.csv)

| 构建与任务 | 对数 | S / I 工具均值 ms | 工具 | 候选 | 整图 | 峰值 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| readahead · SQLite PATR | 2 | 445.11 / 484.36 | +8.82% | +19.26% | +2.75% | −21.04% |
| stream · SQLite PATR | 2 | 448.77 / 440.88 | −1.76% | −4.18% | −5.25% | −21.94% |
| demand · SQLite PATR | 2 | 442.91 / 438.45 | −1.01% | −3.41% | −3.62% | −21.44% |
| readahead · DistilBERT 汇总 | 6 | 342.16 / 306.67 | −10.37% | +0.10% | −8.67% | −14.69% |
| stream · DistilBERT PATR | 2 | 327.39 / 296.88 | −9.32% | −4.71% | −5.26% | −16.65% |
| stream · DistilBERT BPO | 2 | 310.80 / 370.77 | +19.30% | +1.02% | +9.46% | −12.18% |
| stream · DistilBERT TVCache | 2 | 392.78 / 377.45 | −3.90% | −0.12% | −4.50% | −15.25% |
| stream · DistilBERT 汇总 | 6 | 341.90 / 346.35 | +1.30% | −1.30% | −0.32% | −14.72% |
| demand · DistilBERT 汇总 | 6 | 371.96 / 362.03 | −2.67% | +4.08% | −3.77% | −15.09% |

**SQLite PATR。** 同后备文件复现了每图约 63,416 条 I 读提示。stream 将其减至 983 条，降低 98.45%。累计提示处理时间从 309.18 降到 20.91 ms，范围从 3,897.32 降到 59.77 MiB。I 候选均值从 368.07 降至 300.98 ms，S 从 308.64 变为 314.11 ms。I 在两轮的候选均值均下降，工具均值相对 S 分别为 −5.01% 和 +1.61%，整图分别为 −6.20% 和 −4.29%。I 自身工具均值下降 8.98%。本次同时修改解析与预测，未将两者的贡献单独消融，不能把计数器累计时间直接从工具时间里扣除。

**DistilBERT 的历史差距。** 比较表末六列按每图 I 减 S 的毫秒数取算术平均，便于相加。旧受控图在 12 次工具上合计少 58.0 ms，EPCC 原批次变成多 257.0 ms。其中 85.4 ms 来自八个候选，四次发布各多 81.9、38.8、24.9、25.9 ms。最初一次发布读取相同嵌入权重，尚未发生交接，I / S 的平均主缺页数为 575.3 / 111.0，I/O 压力为 100.1 / 43.6 ms。原 EPCC 的第二次发布全部低于 0.52 秒。原先的 +6.97% 包括不同阶段的差距，不能用本轮的秒级异常倒推其原因。

**复测中的第二次发布。** 同文件 readahead 的六对结果中，第二次发布使 I 平均少 440.3 ms，全图工具合计少 436.2 ms。原版的相对优势几乎全部来自 S 慢读。stream 的 BPO 首轮 S / I 在此耗时 1.283 / 1.364 秒，次轮为 0.416 / 1.484 秒。次轮仅这一步相差 1.068 秒，占当轮工具时间差的 90%。两轮均保留。扩大同步预填后，demand 的 I 在三图的每图读提示累计时间均值为 906 ms，TVCache 的四次第二阶段发布仍全部超过 1 秒。按相对值选择 demand 会掩盖绝对耗时的损失。

[独立诊断](diagnostic.csv)中，BPO 第二次发布在 S 上耗时 1.685 秒、I 上 0.422 秒。同期本组 I/O 压力 1.114 / 0.028 秒，CPU 压力均不足 4 ms，含 `filemap_fault` 的阻塞栈样本为 26 / 0。设备按发出时刻计入窗口的读量均约 47.8 MiB。S 的 383 次读中有 102 次服务超过 5 ms，其中 99 次为 128 KiB，最长 29.60 ms。I 的 384 次读最长 0.74 ms。超过 5 ms 的读服务时间并集为 1.254 / 0 秒。这支持文件缺页等待受设备长尾影响。设备事件覆盖整盘，无法直接归到单一文件或确定控制器内部原因。两次诊断分别有 1 / 25 次缺 insert、9 / 7 次重复 issue、9 / 7 次未匹配完成，无未完成事件。计数按整图记录，不能跨阶段相加。窗口压力只覆盖首末采样点之间，不能与设备服务时间相加。

## BPO 的换序与独立制备复核

因 BPO 两轮工具相对差异达到 +4.94% 和 +35.61%，另用 stream 做两组单图复核。每组按 S 先、I 先、I 先、S 先执行，各对开始前满足相同的 20 个平稳间隔。[第一组](recheck.csv)复用主对照的原后备。[第二组](replica.csv)在同一设备上重新制备，镜像和构建标识保持一致，每臂 13 个共享数据文件与原批次没有共用 inode，组内 S / I 仍共享同一组文件。两组运行时间不同，无法隔离数据布局、控制器状态和同期外部负载。下表保留全部样本，单图复核不并入四图主对照。

| 样本 | 对数 | S / I 工具均值 ms | 工具 | 候选 | 整图 | 峰值 | 第二次发布超 1 秒 S / I |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 四图中的 BPO | 2 | 310.80 / 370.77 | +19.30% | +1.02% | +9.46% | −12.18% | 1 / 2 |
| 单图原后备 | 4 | 283.71 / 302.10 | +6.48% | +0.82% | +0.89% | −12.22% | 0 / 1 |
| 单图重新制备 | 4 | 279.88 / 281.95 | +0.74% | +1.24% | −1.53% | −13.30% | 0 / 0 |
| 三组合计，仅描述这十对 | 10 | 287.37 / 306.16 | +6.54% | +1.03% | +1.56% | −12.65% | 1 / 3 |

原后备四对的工具差异为 +4.21%、+2.78%、+21.00%、−0.81%。第三对 I 的第二次发布耗时 1.254 秒，同期 I/O 压力 0.743 秒。独立制备后为 +2.90%、+2.27%、−1.80%、−0.34%，第二次发布均在 0.412–0.442 秒。十对的配对变化中位数为 +2.84%，有两对超过 +5%。四图与单图的前序负载不同，汇总行不代表部署中的发生率。另有一对设备诊断，未加入任何计时估计。

**取舍。** 保留 stream 作为 SQLite 重读优化候选。DistilBERT 的工具相对值随 S 或 I 哪侧发生慢读而改变，后继候选的变化小得多。后续评测建议在两臂间复用同一份封存数据，独立核验准备服务，按预定顺序交替回放并同时展示两臂绝对时间、发布、候选和整图。即使某组无长尾也保留其他组。若要将 stream 用于新的八任务主表，需统一构建重测全部 24 图，本次没有替换历史表。若需要进一步定位设备长尾，可在独立存储设备上重复同一冷读协议，或将物理请求与具体后备文件范围关联。本机另一卷约剩 21 GiB，不能同时容纳 3.39 GiB 镜像和执行器的 20 GiB 保留空间，未在该卷制备。未改变持久刷盘或启动条件。

## 复现

从[已验证的预读安装](../../../../../evaluation/setup/README.md#基础镜像按需预读)出发，在仓库根目录用 Bash 运行。只在对应安装不存在时构建。构建器拒绝覆盖已有安装，demand 串行复用 stream 的临时编译目录。两者都使用原来的 VMM 和服务。制备依赖本地只读 registry 和现有锁定镜像。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.stream_build
/usr/bin/python3 -EB -m evaluation.setup.demand_build
~~~

正式回放和单独诊断的批次必须新建。诊断读宿主整盘块事件，只在独占实验机上启用，勿将整盘事件全部归给当前 VM。

~~~bash
set -euo pipefail
umask 077
run="$PWD/evaluation/run.sh"
base=$(mktemp -d /var/tmp/idax-stream-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
prepare=evaluation.setup.experiment.prepare
matrix=improvements.rollouts.runtime.stream.scripts.matrix
for spec in ref/readahead new/stream demand/demand; do
    dest="$base/${spec%/*}"
    kind=${spec#*/}
    mkdir -m 711 "$dest"
    cp "IDAX_sandbox/build/standard-kvm-$kind/integrated/build-manifest.json" "$dest/manifest.json"
    sudo -n "$run" init "$dest/seed" --guest 1x4096 "--standard-$kind" buffered --guest-expedited
done
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$base/ref/seed" hf sqlite
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$base/new/seed" hf sqlite --source "$base/ref/seed"
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base" run
sudo -n "$run" repeat "$base/new/seed" "$base/new/probe"
for arm in S C; do
    sudo -n "${pin[@]}" /usr/bin/python3 -EB -m improvements.rollouts.runtime.readiness.scripts.probe "$base/new/probe" hf-agent-bpo "$arm"
done
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$base/demand/seed" hf sqlite --source "$base/ref/seed"
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base" demand
recheck=improvements.rollouts.runtime.stream.scripts.recheck
sudo -n /usr/bin/python3 -EB -m "$recheck" "$base/new"
dest="$base/replica"
mkdir -m 711 "$dest"
cp IDAX_sandbox/build/standard-kvm-stream/integrated/build-manifest.json "$dest/manifest.json"
sudo -n "$run" init "$dest/seed" --guest 1x4096 --standard-stream buffered --guest-expedited
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$dest/seed" hf
sudo -n /usr/bin/python3 -EB -m "$recheck" "$dest" --independent-of "$base/new"
~~~

在本批原位置保留私有回执后，以下命令可以在删除运行层和制备文件后执行。新批次因实际计时差异不做逐字节比较。

~~~bash
set -euo pipefail
: "${base:?请指定原私有回执目录}"
out=$(mktemp -d)
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.stream.scripts.matrix "$base" audit --out "$out/results"
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.stream.scripts.diagnose "$base/new" "$out/results/diagnostic.csv"
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.stream.scripts.recheck "$base/new" --audit "$out/results/recheck.csv"
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.stream.scripts.recheck "$base/replica" --independent-of "$base/new" --audit "$out/results/replica.csv"
for table in runs pairs phases preparation host comparison diagnostic recheck replica; do
    sudo -n cmp "$out/results/$table.csv" "improvements/rollouts/runtime/stream/results/$table.csv"
done
~~~

核对 BPO 汇总行时按图和轮次配对。诊断样本不参与。

~~~bash
/usr/bin/python3 -EB - <<'PY'
import csv
from pathlib import Path
from statistics import geometric_mean, median
def rows(name):
    with (Path('improvements/rollouts/runtime/stream/results') / (name + '.csv')).open() as f:
        return list(csv.DictReader(f))
main = [r for r in rows('runs') if r['variant']=='new' and r['graph']=='hf-agent-bpo']
ratios = []
for group in (main, rows('recheck'), rows('replica')):
    for rnd in sorted({v['round'] for v in group}):
        pair = {r['arm']: r for r in group if r['round']==rnd}
        ratios.append([float(pair['I'][k])/float(pair['S'][k])
                       for k in ('tool_mean_ms','child_ms','seconds','peak_gib')])
assert len(ratios) == 10
print([round(100*(geometric_mean(a)-1), 2) for a in zip(*ratios)])
print(round(100*(median(r[0] for r in ratios)-1), 2))
PY
~~~

## 检查与清理

- 两套实验内核均完成真实构建。运行 `evaluation/run.sh test` 通过 85 项，`evaluation/run.sh check` 通过。以下专项检查通过 77 项，与统一测试有重叠。包括编译实际补丁的读路径片段，检查未绑定、跨代、尾页、普通页、关闭开关、重复页与大读边界。
- 主对照 48 次、BPO 单图复核 16 次、独立诊断 2 次，66 次均通过。核对 14 份制备清理与 66 份运行服务清理回执、cgroup、文件描述符、挂载、映射和硬链接。移除本批临时只读 registry、制备数据、运行层、中间编译对象与补丁临时树。保留两个独立安装与工作区外的私有回执。未调用模型，未变更冻结图或执行计划。
- 清理后从私有回执重生成本阶段 9 张表、EPCC 8 张成本表和受控基准 10 张表，逐字节一致。原阶段的复算条件保持不变。

~~~bash
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider improvements/rollouts/runtime/tests improvements/rollouts/controlled/tests improvements/standard-kvm/tests evaluation/workloads/tests/runner/test_standard_target.py
~~~
