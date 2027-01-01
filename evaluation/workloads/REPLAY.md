# 六张 BPO 的系统回放

[任务名与摘要](README.md) · [构图](graphs/README.md) · [实验数据](../test1-e2e/bpo/README.md) · [构建](../setup/README.md)

## 实验边界

| 系统 | 构建和路径 | 宿主整组上限 |
| --- | --- | ---: |
| A · AgentENV | upstream `002da420`，OverlayBD | 32 GiB |
| S · TrEnv-X 同栈代理 | `standard-kvm-batched-report`，`946901b4`，保留缓存 | 12 GiB |
| I · IDAX | 同 S 构建，执行臂 `C`，`--handoff indexed`，Linux 原生宿主回收 | 12 GiB |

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
* `source.json` 记录采样号、S/I 登记、三系统的执行批号和公共配置。`cost.csv` 中的 `digest` 和 `result_sha256` 分别标识冻结图和实际回执。内存表用分支和从 1 起算的序号定位[命令](trajectories/README.md)。

## 执行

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
