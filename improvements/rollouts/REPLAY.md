# 开放式 rollout 的三组离线回放

[执行约束](../current/ADJUSTMENTS.md) · [采样与输入核账](TASKS.md#采样入口与范围) · [本批进度](../current/PROGRESS.md) · [清除版构建](../../evaluation/setup/README.md#每次保存清除-guest-普通文件缓存) · [逐页诊断口径](results/OBSERVATIONS.md)

以下是运行与复算说明。命令没有产生本轮测量结果。整批 24 图通过[清单检查](../../evaluation/workloads/rollout_inventory.py)后，才可启动诊断或计时。系统测试端需要仓外批次目录 `B` 下的 `audit/manifest.csv`、`frozen/` 中的 24 张图和八份输入，不需要原始采样、历史模型回答或任何 API 凭据。旧图、残缺图、未核账的完整图及来自另一批次的独跑投影均不可用。

## 执行

从仓库根运行，先确保上游采样已结束，服务与 VM 已清理。制备使用本地镜像仓库、标准 KVM、ublk 和同一份已构建的 `standard-kvm-clear`，需要 NUMA 0 和 CPU 8 到 54 中的偶数编号。以下首个代码块只针对尚未制备的新测试端目录。已制备时，保留原始清单和只读后备，直接执行第二个代码块。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
sudo -n /usr/bin/python3 -EB -c '
import sys
from pathlib import Path
from evaluation.workloads.rollout_inventory import approved
print(len(approved(Path(sys.argv[1]))))
' "$B"
sudo -n cp --no-clobber IDAX_sandbox/build/standard-kvm-clear/integrated/build-manifest.json "$B/manifest.json"
sudo -n evaluation/run.sh init "$B/seed" --guest 1x4096 --standard-clear buffered --guest-expedited
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 \
    /usr/bin/python3 -EBu -m improvements.stream.scripts.prepare "$B/seed" \
    maven c4 hf tokens retail sqlite django xarray
~~~

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 \
    /usr/bin/python3 -EBu -m improvements.rollouts.scripts.suite "$B" run "$B/report"
~~~

[整批入口](scripts/suite.py)先按清单逐图执行独立的 S、D、I 三组[诊断](scripts/diagnose.py)，共 72 组。逐组核验后再进入[无探针计时](scripts/cost.py)。S 为只共享基底的同栈代理，D 为同一代理且每次实际保存开启 `--clear-cache`，I 为 `C --handoff indexed`。诊断在同一执行器上附加 file_rq 和宿主页框采样。计时使用 `evaluation/run.sh repeat` 和 `replay`，每个试次新建独立目录并执行组前检查。两类回放均使用原冻结图、零等待、每 VM 1 vCPU 和 4 GiB、整组 12 GiB、无交换、20 个连续一秒平稳区间和同任务的只读镜像后备。

- 每张完整图第一轮按 S、D、I，第二轮反序，整图共 144 组。图即使没有共享、提前结束、工具报错或交付失败也保留。每图另选按冻结图次序最后一个直接后继均为终局的真实分叉点，各后继分别生成[单路投影](../../evaluation/workloads/suffix.py)。按同一三组两轮执行，第二轮同时反转后缀次序。独跑重建原祖先链并执行原命令和原检查，后缀窗口从该路 FORK 开始到 RETIRE 完成。没有这种分叉时 `solo_paths=0`，不制造额外分叉。
- [回执核对](scripts/receipts.py)重算命令、含持久 shell 状态的反馈、退出状态、隔离、父退出、RAM 层、增量来源及保存释放顺序。核对实际构建、开关、零驻留、FLUSH、资源释放、组间无重叠和同一后备。单独保留真实耗时及慢样本，不把探针数据混入成本。
- 发生首处分歧、回执缺失、资源上限异常或其他核验失败时立即退出。保留组目录内的反馈、失败事件和原始回执，`status.csv` 列出未完成项。已有目录只核验，不覆盖或自动重试。先查明失败原因，核对本批进程、挂载、快照、打开文件和磁盘占用。归档核验所需材料后，按仓库约定仅释放本批一次性资源。

## 输出与复算

仅复算时执行下列命令。需要原路径上的冻结输入、批准清单、构建清单、`seed/target.json`、各组的 `target.json`、`ready.json` 和 `replay/` 回执，含[诊断流及帧样本](results/OBSERVATIONS.md)。不需要再次制备、启动 VM、联系模型或保留独跑派生图。输出目录必须未创建。

~~~bash
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.scripts.suite "$B" report "$B/recomputed"
~~~

| 输出 | 核算内容 |
| --- | --- |
| `status.csv` | 24 图分母，逐图记录诊断和计时状态、独跑后缀数。仅全表两阶段均为 `verified` 时完成。 |
| `sharing.csv` | 每图、基线、共同进度点、分叉点及子集的读者、覆盖率、冗余、增益和消除比例。无分叉为零，未配对留空。整图只取去重后的单点最大值。离散观测不估算驻留积分。 |
| `diagnostics.csv`、`versions.csv`、`operations.csv` | 诊断覆盖、增量文件及版本页、清理状态、后继跨时间需求，区分 TOOL、评分、交付摘要与终验。跨时间需求不能替代并发帧数。 |
| `cost.csv`、`saves.csv` | 整图与独跑分行。新增 RAM 按每次实际保存的最新层累计。清除扫描与复查已包含在保存耗时。恢复到首个 TOOL 反馈只统计有 TOOL 的恢复。每组列出整图峰值、时延、工具 p95、GiB·s 及后继窗口。 |
| `effects.csv` | 同图同轮相对 S、D 各自计算 `100 × (I / 基线 − 1)`，零分母或未观测项留空。独跑不并入整图估计。 |

`successor` 和 `concurrent` 分别取至少一路、至少两路后继同时处在 FORK 完成至 RETIRE 开始之间的时段并集。按整组内存曲线在窗口内积分，三路并发只算一段。窗口为空时总时长和积分为零，均值留空。独跑的跨分支共享为零。全组内存还包括服务、后备和 RAM，不能据此反推共享帧数，也不能把共享增益与父 RAM 的变化相加。

共享表中的 `no_fork` 也涵盖每个保存点至多只恢复一路的链。真实分叉却无共同进度点记 `unaligned`，没有完整帧对记 `no_observed_pair`，两类都保留未知增益。`unaligned_S`、`unaligned_D`、`unaligned_I` 按各组未对齐的时点统计候选页观测次数，同一页跨时点可能重计，不能换算成驻留量。`after_clear` 的覆盖率以 D 已确认直接后继共同重建的页为分母，两边帧不完整或读者不齐也进入分母。
