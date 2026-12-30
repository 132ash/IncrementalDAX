# 逐组冷启动、工具长尾与主实验计量

2026-12-27 · [主实验方案](../../../../../evaluation/docs/README.md) · [原八任务](../../../controlled/llm/results/ACCEPTANCE.md) · [上一轮读路径改动](../../stream/results/ACCEPTANCE.md) · [逐组原值](runs.csv) · [配对](pairs.csv) · [分阶段](phases.csv) · [汇总](summary.csv)

**保留 stream，停止扩大预读。** 逐组检查和离线计量通过本轮复核。秒级冷读长尾仍有历史证据。现有结果不足以证明其消失，也不能给所有任务承诺工具回退小于 5%。

## 问题与取样

原 [EPCC 两轮](../../../controlled/llm/results/pairs.csv)共 48 对。工具均值回退超过 5% 的 9 对都来自 36 对数据任务，其中 DistilBERT 三种图共 6 对、C4 BPO 与 TVCache 各 1 对、SQLite PATR 1 对。所选三图覆盖这三类任务，保持冻结命令、布局、评分、读集和分叉不变。慢样本指同轮同图 12 次工具的算术均值 I/S > 1.05，单次发布耗时另报。C4 单次发布常规就超过一秒，不能把耗时超过一秒的所有事件都判为异常。

验收同时考察两边绝对耗时、同轮差值、回退次数、峰值、缓存、保存、恢复和整图。若加大预读使两边都变慢，即使配对差距缩小也不采用。原先的 [stream](../../../../../idaxfs/linux/idax/standard-kvm/stream.patch) 已在命中交接页的单页读上减少重复解析和错误预测。本轮进一步检验未交接的基础镜像缺页，保持该改动不变。

## 构建、条件与分母

- **normal** 为 `standard-kvm-stream`。S 仅共享基底，是论文 TrEnv-X 的同栈代理。I 对应 C 加 `--handoff indexed`，读回 `handoff_mode=3` 和 `discard_handoff=Y`。基底映射采用 `MADV_NORMAL`，每个 VMM 读回 `base_normal=1`。
- **seq** 为单独的 [readaround 构建](../../../../../evaluation/setup/readaround_build.py)。[VMM 补丁](../../../../../IDAX_sandbox/src/firecracker-standard/readaround.patch)只将完整只读基底映射的缺页建议改成 `MADV_SEQUENTIAL` 并增加计数，读回 `base_normal=0`、`base_sequential=1`。两构建都要求 `base_failed=0`。给出建议时不主动读盘。两个构建沿用相同内核、服务、工具和默认预填预算，其余二进制摘要相同。回退只需用 stream 新建批次。常规安装未改。
- [制备](preparation.csv)先在 normal 的 S 上创建三份后备，其他三组分别核对身份并复用只读文件，独立验证 FLUSH，元数据分离。每个任务的四组共享相同设备、inode、大小与修改时间。表中逻辑大小含共用文件，不能累加为实际占用。构建和制备均在计时前完成。
- 标准 KVM，1 vCPU、4096 MiB，整组 12 GiB、禁 swap，绑 NUMA 0、CPU 8 至 54 的偶数核。buffered RAM 下层、加速 RCU、断网、关闭 KSM。每一臂各用一个新批次，检查连续 20 个约一秒的平稳间隔。按注册后备文件验证初始驻留为零，图内自然缓存，零模型等待。无全局缓存清除、额外预热、同步、诊断或等待。每组验收包含原始反馈、图与镜像、父退出、分支祖先、交接与回收计数、逐 VM 开关、RAM 摘要和服务清理。恢复承诺限于同机。
- [调度](../scripts/matrix.py)按 normal 首轮、seq 首轮、seq 次轮、normal 次轮。每轮依次 DistilBERT BPO、C4 BPO、SQLite PATR，首轮依次 S/I、I/S、S/I，次轮各自反序。**25 次尝试，24 次成功，12 对**。首次制备后提前关闭本地只读 registry，S 在创建首个 DistilBERT VM 时解析镜像失败，尚未执行工具。保留失败回执（SHA-256 `be1b5cb1e060a35a4d06145fcaedc4502e6fd2908e87129b3ef134e3a4b064b3`），核实清理后恢复同一只读服务，从首组开始执行。全部完成样本均纳入。

24 组的预检各观察 20–59 个间隔，末尾连续 20 个达标。峰值均能定位在计时窗内，监控的最大采样间隔为 134.69 ms，时延计时不依赖该采样频率。未发生触顶、OOM、错读或未释放的句柄。构建摘要与冻结图摘要保留在每组原值中。

## 本次逐组复核结果

下表仅用 normal 的 6 对，按每图每轮算术均值的配对比取几何平均，负值表示 IDAX 更小。内存取整组高水位，page cache 取整图时间均值。比较的分母都是同轮 S。逐组峰值、均值、积分、时延分位数和开关对应构建见[原值](runs.csv)，两臂绝对时延见[汇总](summary.csv)。

| 图 | 内存峰值 | page cache | 工具均值 | 保存 | 恢复 | 整图 | 两轮工具均值变化 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| DistilBERT BPO | −13.09% | −17.06% | +1.36% | −27.48% | +6.77% | −5.15% | +3.77%、−1.00% |
| C4 BPO | −22.72% | −26.25% | −5.85% | −12.74% | +9.75% | −7.22% | −14.00%、+3.08% |
| SQLite PATR | −21.45% | −16.78% | −3.88% | −12.82% | −3.82% | −2.56% | −7.74%、+0.14% |
| 三图 | −19.20% | −20.15% | −2.84% | −17.99% | +4.07% | −4.99% | 超过 +5% 共 0/6 |

**长尾风险仍在。** 本轮工具均值最差是 DistilBERT 首轮，S/I 为 282.90/293.56 ms，差 10.66 ms。该图四次第二阶段发布在 0.421–0.445 秒之间。[此前同构建十对](../../stream/results/ACCEPTANCE.md#bpo-的换序与独立制备复核)有 2 对工具均值回退超过 5%，最差 +35.61%。[当时的独立诊断](../../stream/results/diagnostic.csv)也曾在 S 一侧观察到文件缺页阻塞和慢设备读。逐组预检减少了启动前可观测的干扰，无法约束后续读服务时间。两次测量的准备文件、时间段和设备状态不同，没有独立估计预检的因果效果。

**基线也会波动。** C4 首轮 S 的四次发布均值比 I 高，第二次发布为 2.670/1.970 秒。次轮 S 的整图工具均值从 947.00 降至 761.75 ms，I 从 814.41 降至 785.18 ms，相对差值翻转。两轮候选工具均值仅差 −0.24%。SQLite 的 I 读提示为 986 和 984 次，保留了 stream 对重复提示的抑制。首次发布两边均约 1.6 秒，已有约 0.63–0.66 秒 I/O 压力，当时未发生交接。

**恢复仍有代价。** 保存均值 S/I 为 374.23/306.92 ms，恢复为 292.93/304.84 ms。按[逐组字段](runs.csv)分开三次主干继承和八次候选恢复。两张 BPO 图共四对，按每臂 32 个候选事件做算术平均，完整恢复为 424.91/460.26 ms，其中发起恢复到请求返回为 377.16/416.16 ms，持久 shell 重连为 16.93/16.75 ms。增加集中在请求阶段。并发路径会重叠，差额不能乘八当作整图损失。目前没有时序细分证据把请求变化归因于某一绑定或预填操作。SQLite 每波两路，其候选恢复为 192.95/183.64 ms。

### 为什么放弃顺序预读

| 图 | normal 工具 S / I，ms | seq 工具 S / I，ms | normal 整图 S / I，s | seq 整图 S / I，s |
| --- | ---: | ---: | ---: | ---: |
| DistilBERT BPO | 285.53 / 289.41 | 328.82 / 326.92 | 6.90 / 6.55 | 7.16 / 6.89 |
| C4 BPO | 849.34 / 799.66 | 1273.69 / 1286.61 | 14.52 / 13.47 | 19.62 / 22.30 |
| SQLite PATR | 548.15 / 526.87 | 570.51 / 565.56 | 12.78 / 12.45 | 13.03 / 12.91 |

两轮几何均值显示，三图两侧的绝对时间都上升。seq 工具相对回退超过 5% 也是 0/6，整图超过 5% 有 1/6。只看回退次数会漏掉共同退化。

- [分阶段表](phases.csv)分别取两策略下 C4 两臂两轮的 16 次发布。发布时延中位数从 1.694 增至 3.159 秒，采样窗口内的 cgroup CPU 用时中位数从 1.631 增至 2.603 秒，I/O PSI some 中位数从 0.042 增至 0.511 秒。说明顺序建议下读路径 CPU 与阻塞都增加。PSI 只覆盖事件内首末采样间隔，不能与 CPU 用时相加。
- 另有一次独立的秒级启动长尾。seq 首轮 C4 的 S/I 整图是 19.258/24.956 秒，启动为 0.941/6.870 秒，I 仅启动期 I/O 压力即达 5.167 秒，CPU 压力约 6 ms。此时尚未产生交接。次轮两侧启动均恢复到 1.1 秒以内，但整图仍约 20 秒。该样本保留在原位。

**停止条件与后续。** 前轮同步扩大预填、本轮改变基础镜像读建议都引入直接成本。按现有证据停止改变系统参数，不改动工作负载来掩盖回退。若同一图在独立制备并交换顺序后反复出现同一侧同一阶段的额外读等待，再用独立块事件和阻塞栈诊断。若主实验中 BPO 的并发恢复请求持续变慢并影响整图或首次反馈，另开 [fork 时间线诊断](../../../../../evaluation/checkpoint/README.md#如何定位保存和恢复中的开销)，分开存储创建、映射、预填及解冻。

## 八任务原回执补表

[补表](epcc.csv)按 `result_sha256` 与 [96 行原值](../../../controlled/llm/results/runs.csv) 一对一连接。原始图摘要、构建、内存、工具、首反馈、保存与恢复总时长和整图核账通过。[复算](../scripts/history.py)按相同窗口将宿主 `file − shmem` 单独积分，完整保存及恢复分别按事件数平均。S 和 I 均为原 readahead，平稳检查在每轮开始时执行。无法事后补齐逐组预检。

| 范围 | 对数 | 缓存均值 S / I，GiB | 缓存积分变化 | 保存 S / I，ms | 恢复 S / I，ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 六个数据任务 | 36 | 1.009 / 0.775 | −26.25% | 484.52 / 371.69 | 271.30 / 270.93 |
| Django、Xarray | 12 | 0.631 / 0.627 | −3.11% | 177.48 / 178.41 | 240.74 / 240.83 |
| 全部 | 48 | 0.898 / 0.735 | −21.04% | 376.94 / 309.38 | 263.31 / 263.07 |

缓存已计入总内存，含文件后备 RAM 层。采样峰值取此序列自身的最大值。不能据此认定 guest 中有多少页共享。工具、C/R、整图与监控边界详见[五类指标](../../../../../evaluation/docs/README.md#每组的五类指标)。

## 复现

从现有 [stream 安装](../../../../../evaluation/setup/README.md#交接页重读与大读预填)开始，仅在 readaround 尚未安装时执行构建。回放期间保持镜像只读解析服务。以下命令从仓库根用 Bash 执行，计时顺序与本次一致。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.readaround_build
~~~

~~~bash
set -euo pipefail
umask 077
run="$PWD/evaluation/run.sh"
base=$(mktemp -d /var/tmp/idax-latency-XXXXXXXX)
chmod 711 "$base"
mkdir -m 711 "$base/seq"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
prepare=evaluation.setup.experiment.prepare
matrix=improvements.rollouts.runtime.latency.scripts.matrix
for kind in stream readaround; do
    dest="$base"
    if [[ "$kind" == readaround ]]; then dest="$base/seq"; fi
    cp "IDAX_sandbox/build/standard-kvm-$kind/integrated/build-manifest.json" "$dest/manifest.json"
    sudo -n "$run" init "$dest/seed" --guest 1x4096 "--standard-$kind" buffered --guest-expedited
done
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$base/seed" c4 hf sqlite
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m "$prepare" "$base/seq/seed" c4 hf sqlite --source "$base/seed"
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base" run --round r1
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base/seq" run --round r1
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base/seq" run --round r2
sudo -n /usr/bin/python3 -EB -m "$matrix" "$base" run --round r2
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.latency.scripts.audit "$base" "$base/cost"
sudo -n "$run" main-report "$base/report" "$base"/r{1,2}-0{1..6}
~~~

原八任务的私有批次路径由 `EPCC_ROOT` 指定，按原轮次读取。导出目录须为新路径。

~~~bash
sudo -n "$run" main-report "$base/history" "$EPCC_ROOT/r1" "$EPCC_ROOT/r2"
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.runtime.latency.scripts.history "$base/history" "$base/epcc.csv"
~~~

## 验收与清理

- [逐组复算](../scripts/audit.py)核对 24 份成功回执、12 份准备记录和两轮顺序。通用报表从 25 份回执导出 24 行原值、984 行计时事件和 1 行启动失败。清理后再次复算，已发布表逐字节一致。既有六任务、八任务和读路径复核的历史表也逐字节一致。
- 通过 VMM 定向测试 35 项、`evaluation/run.sh test` 89 项和 `evaluation/run.sh check`。另批运行阶段、构建和夹具相关测试，100 项及 6 个子测试通过，包含与统一入口重合的测试。裁窗函数迁入共用执行器后修正了一处旧测试的导入路径，恢复拆分新增断言也已通过。检查了当前文档的本地链接、示例语法与仓库布局。
- 确认本批 VM、快照和服务退出，核验 25 份服务与 12 份制备清理记录，检查 cgroup、挂载、映射、打开文件、ublk、凭据及全部 42 组多链接文件。停止并移除本批临时 registry，删除本批运行层和制备缓存，释放约 12 GiB。脱敏表保留在本目录，私有回执、清理凭据和构建清单留在工作区外。保留可重用的构建安装。其他批次与来源未确认的外部导出未动。
- 经专项授权，两份旧计划原文移至[只读归档](../../../../standard-kvm/plans/)，有效排障内容见[检查点文档](../../../../../evaluation/checkpoint/README.md#如何定位保存和恢复中的开销)。除本次要求重写的主实验文档，事前记录的 17 份计划及受保护文档摘要均保持不变。[历史路径说明](../../../../REFERENCES.md#历史派生文件与验证夹具)记录了移除的派生图片、停用夹具和包装脚本以及保留的汇总表。
- 本次未新增在线采样，未重跑全量 24 图或上游 A。Firecracker + XFS reflink 与 E2B 尚未适配，五系统主表、饱和部署和长程服务仍待验证。该阶段没有测量断电恢复和跨机迁移。
