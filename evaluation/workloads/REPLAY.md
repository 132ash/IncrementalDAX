# 六题三图的系统回放

[任务名与摘要](README.md) · [构图](graphs/README.md) · [实验数据](../test1-e2e/README.md) · [构建](../setup/README.md)

## 实验边界

| 系统 | 构建和路径 | BPO 宿主整组上限 |
| --- | --- | ---: |
| A · AgentENV | upstream `002da420`，OverlayBD | 32 GiB |
| S · TrEnv-X 同栈代理 | `standard-kvm-batched-report`，`946901b4`，保留缓存 | 12 GiB |
| I · IDAX | 同 S 构建，执行臂 `C`，`--handoff indexed`，Linux 原生宿主回收 | 12 GiB |

新增 PaTR、TVCache 每图的 A、S、I 使用同一上限。C4 和 fastText 的 BPO 实测峰值超过 12 GiB，Maven 和 PDF.js 有四路同时构建、安装或转译的风险，使用 32 GiB。Xarray 和 Cython 结合既有峰值、并发测试与保留父快照评估，使用 12 GiB。只对同预算且未受限的观测计算变化率。

全部禁用交换，每台 VM 1 vCPU、4096 MiB。使用 NUMA 0、CPU 8–54 偶数核，冷后备，连续 20 个平稳间隔。客机 DAMON 保留。每图每系统一次，零模型等待，无手动清缓存、独立后缀或页级探针。首处分歧即停，保留原始证据。

## 输出与复算

在仓库根运行。普通检查无需 KVM、管理员权限或模型。`--raw` 需要实验机私有输入，仅读取已结束的回执。汇总默认输出 CSV，可在命令末尾指定单题。

~~~bash
evaluation/run.sh check
evaluation/run.sh e2e asi-summary
evaluation/run.sh e2e asi-memory pdf
sudo -n evaluation/run.sh corpus verify --raw
sudo -n evaluation/run.sh e2e verify --raw
~~~

* `cost.csv` 含整图墙钟秒、峰值与平均 GiB、积分 GiB·s、工具读写、恢复延迟、各类终点和上限事件。
* `saves.csv` 按保存点记录耗时、RAM 导出量及交接信息。`trunk1` 是第二段主干结束时的累计切点。
* `memory.csv` 记录读量最大的工具、可测窗口内映射增幅最大的工具、各终点客机累计回收量的最大值及宿主扫描量。`measured_tools` 是窗口内至少有两个采样点的工具数。分支可能继承祖先计数，不能累加。
* `source.json` 记录采样号、登记、三系统的执行批号和公共配置。`cost.csv` 中的 `digest` 和 `result_sha256` 分别标识冻结图和实际回执。内存表用分支和从 1 起算的序号定位[命令](trajectories/README.md)。

## 执行

### 复用原 BPO 并执行两张新图

先完成[续采与离线冻结](SAMPLING.md#从已核验的-bpo-续采)，或对已有三图的 C4 运行 `sudo -n evaluation/run.sh corpus export c4 "$base"`。`base` 是仓外单题目录，`task` 是公开任务名。核对同批来源、BPO 文件和输入逐字节一致、宿主和 NUMA 0 容量、冷态与开关配置。已有观测只跑上面的复算命令。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
evaluation/run.sh e2e "$base" asi-prepare-remaining "$task"
evaluation/run.sh e2e "$base" asi-run "$base/report"
evaluation/run.sh e2e "$base" asi-report "$base/recomputed"
sudo -n diff -qr "$base/report" "$base/recomputed"
evaluation/run.sh e2e "$base" asi-release
~~~

准备时将两张新图的摘要、构建、配置与预算锁入 `asi.json`。续采题直接读取上游制备层及其释放回执，C4 单独制备 A。S 和 I 各有独立元数据、开关和 FLUSH 核验，复用只读镜像文件。先 PaTR 后 TVCache，每图按 S、I、A 顺序执行。冷态检查和计时期间宿主不安排其他任务。每格核验并清理运行层，跨图检查后备身份，两图结束再统一释放镜像。每图报告单列 `memory.csv`。

已存在的单元只读取回执。中断后使用新的报告输出路径复核，首差、触顶或未关闭的单元须先停查。原始读数、比较依据与清理证明留在仓外。

### 独立 BPO 对照

只有需要新测量时才执行。先核对两种[安装清单](../setup/README.md)、集成环境和[锁定镜像](inputs.py)。本地镜像仓库必须提供本题对应的 manifest 摘要，尤其注意 Xarray 使用 `xarrayclean`。下例选择 `xarray`，其余任务名为 `maven`、`fasttext`、`c4`、`cython` 和 `pdf`。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
umask 077
task=xarray
parent=$(mktemp -d /data/idax-bpo-XXXXXXXX)
base="$parent/$task"
sudo -n evaluation/run.sh corpus export "$task" "$base"
evaluation/run.sh e2e "$base" asi-prepare "$task"
evaluation/run.sh e2e "$base" asi-run "$base/report"
evaluation/run.sh e2e "$base" asi-release
evaluation/run.sh e2e "$base" asi-report "$base/recomputed"
sudo -n diff -qr "$base/report" "$base/recomputed"
~~~

`corpus export` 校验采样、冻结文件及所需私有终验，目标须是仓库外尚不存在的绝对路径。`asi-prepare` 将图摘要和三组预算写入登记，S 与 I 使用相同后备，A 单独制备。`asi-run` 依次执行 S、I、A，前一组核验并释放后方可启动下一组。已启动的单元不会重复派发。

成功后 `asi-release` 核验引用并释放本次制备层。`asi-report` 从关闭的回执重建 `status.csv`、`cost.csv` 和 `saves.csv`。失败时先核查运行中进程、VM、挂载、映射和打开文件，只清理属于该次且已解除引用的资源。新的私有报告不自动替换[已发布结果](../test1-e2e/bpo/RESULTS.md)。

## 主表五项指标

每格按峰值内存、平均内存、工具时延、内存积分、整组上限排列，分别取 `cost.csv` 的 `peak_gib`、`avg_gib`、`tool_mean_ms`、`gib_s`、`cap_gib`。峰值是宿主整组 cgroup 的 `memory.peak`，`peak_ambiguous` 标示峰值时刻是否可能落在整图边界以外。内存积分按整图时间窗裁剪 `memory.current` 的采样区间，平均内存等于该积分除以整图墙钟秒数。工具时延为实际 TOOL 事件的平均毫秒数，包括非零退出。并发调用各自计时，折叠前缀只计一次，不能用墙钟除以调用数。取数见[内存窗口](runner/waves.py)与[事件分布](runner/main_report.py)。

## 六题三图回放经验

18 张图在三个系统各有一份通过复算的整图回执。每格只采一次，经历过中断和修复，不能以 54/54 估计以后一次成功的概率。保留原始输出、实际退出码和比较后的标识，分别统计逐字一致、按已登记规则一致和未解释差异。只要符合本图的规则就继续执行。主表中的终验比例衡量任务解答，原图里本来就有的报错和失败也必须重现。

| 读数或差异 | 如何判定 | 证据 |
| --- | --- | --- |
| 耗时、地址、日志时钟、训练速度、进程号和日历提示 | 只处理指定字段。核对其余正文、行号、平台、测试数、损失和精度。PDF.js 新登记按日历月锁定警告范围，复算旧批仍按旧上界 | [fastText、Maven](../test1-e2e/patr/ACCEPTANCE.md#fasttext-训练日志)、[PDF.js](tasks/pdf/browserslist.py) |
| 顺序、临时文件和调用栈 | 必须能恢复同一清单、编号、失败详情、源码位置及多次读日志间的交叠。截断输出不能只比较首尾 | [Jasmine](../test1-e2e/tvcache/ACCEPTANCE.md#pdfjs-四路来源与显示核对)、[Cython](../test1-e2e/patr/ACCEPTANCE.md#cython-采样与核验) |
| 管道 `head` 提前退出 | 只认已验证的图、分支、命令和两份完整反馈。Xarray BPO 为 141 或 2，TVCache 为 141 或 0。其他管道不能按退出码一概放行 | [公共实现](common/replay/pipeline.py)、[Xarray](../test1-e2e/tvcache/ACCEPTANCE.md#xarray-首差与复验) |
| 盘空间、构建包尺寸 | 用同次文件系统读数或独立构建的成员与载荷验证。工具读错版本、文件缺失或安装内容变化须停查 | [C4](../test1-e2e/patr/ACCEPTANCE.md#c4-首差与复验)、[Cython](../test1-e2e/tvcache/ACCEPTANCE.md#cython-真实分叉和复验) |
| 随机算法输出 | 只有 Cython PaTR 根起 T25 按授权检查点数范围、维度和进度一致性。其他数值、测试结论和后续依赖保持原判据 | [独立复现与例外](../test1-e2e/patr/ACCEPTANCE.md#随机简化探针例外) |
| 峰值、积分、扫描与时延波动 | 按原值报告。触顶、OOM、超时、服务崩溃或延迟超标按实验判据单列，不修改反馈规则 | [六题主表](../test1-e2e/README.md) |

### 降低再次中断的风险

1. 启动前对齐冻结图、镜像 manifest、私有终验、离线依赖、持久 shell、DNS 与 localhost、规则登记及所需参考文件。裸调 Engine 时也须带上这些输入。复用同题只读后备，隔离运行层、快照和 VM。跨题同时运行时提前确认四份 manifest 都可解析。
2. 不用日志归一化扩大共享前缀。播放和复算采用同一套字段检查，保存真实输出。对已确认的读数变化无需新一轮工程试验。TVCache 复算按需一次索引原始反馈，Jasmine 先按已知反馈定位再核对命令，未变换的反馈复用原标识。
3. 未知差异先停相关派发，保留首差、已发未回和清理证据。检查命令、输出、状态、产物版本、父链和下游读取。供对照的原采样也可能失败。缺少依赖导致失败数变化、错读、泄漏、父代未退出或反馈缺失均不能归为噪声。
4. 只有独立验证能解释环境或显示差异，且反例仍能被拒绝时，才为对应操作增加规则并对三个系统同样应用。已合格回执只复算。按本次授权，对符合条件的中断清理旧组后用新 VM 整组无模型回放，保留失败分母。禁止向旧 VM 重发结果未知的请求。
