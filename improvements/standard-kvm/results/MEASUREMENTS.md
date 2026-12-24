# 标准 KVM 基线的回执和复算

2026-12-21 · [基线表](baseline.csv) · [验收](ACCEPTANCE.md)

## 计时口径变更

用户在任何 K 整图开始前明确取消录制等待。Xarray 与 Ruff 都使用 `--wait zero --cap 30.5`。不改原图、不请求模型。Ruff 原始 91 个 WAIT 事件仍在，分支相加的录制值 431.959942143 s 只表示历史输入。计时回放不调用等待，仍逐个记下事件边界。保留实际工具、评分、终验、冻结提交、父退出、恢复到可执行、版本与隔离核验、句柄释放所需的时间。准备、服务关闭与离线核验释放分列。

重启后的 B、O 如需与本批 K 比较，必须也使用两图零等待。历史录制等待成本与本批分开。

## 私有批次

在同一台物理机的仓库根执行，使用 root 持有的 0700 目录。批次为 `/data/idax-standard-kvm-IHCqR5Uo`。定位时用 `lock-zero.json` 的 SHA-256 `7615eb474903dc07884159c82c7b11b8a151a58a35a3c0b675beec6a77a9f761` 交叉核实。原宿主启动标识含换行的 SHA-256 为 `3cd95c15c3724480b21734ea8b276335ab9ed698c22eb7de1ae6ae7f6c6df245`。

- `meta/before.txt`、`tree.before`、`diff.before`、`plans.sha256` 和 `initial.log` 记录工作树与初始校验。`host.json` 仅为[独立空 VM 探测](../../../evaluation/setup/kvm_probe.py)，私有调用与执行器分开。拓扑、调频、KSM、THP、内存压力、卷与负载另见 `meta/host.log`。
- `lock/` 保存 A、C 和专用 VMM 的实际安装制品、原清单、file_rq.ko 与 fixture。复制会改变 inode 和设备记录。副本先逐一比对相对路径、大小和内容，再以本地文件身份生成 `archive-manifest.json`，重新通过校验且 build ID 不变。现有安装继续使用原清单。必要时在独立目录恢复副本，重新核验内容、构建标识及文件身份。
- `oci/` 下的三个 skopeo dir 副本保存实际 manifest、配置和所有层。重启后优先直接核验本地 registry 的摘要。缺失时用 `skopeo copy --preserve-digests --dest-tls-verify=false dir:目录 docker://本地仓库:新标签` 恢复到原 repository，不覆盖既有标签。回放只按摘要访问。
- `locked-inputs/` 保存输入、脚本和图。独立复算 K 必须还原测量时的脚本和输入。`oracle/` 保存独立参考输出，`ref3/` 保存冻结结果和逐项核对值。原始反馈、地址、日志和映射只在私有目录。
- `diag` 是 K 的 gate 与 ept-held，`diag0` 是 K0 的 ept。`K0-页序-1`、`K-页序-轮次` 分别保存独立微测。正式图按 K-xarray-1、K-ruff-1、K-ruff-2、K-xarray-2、K-xarray-3、K-ruff-3 串行运行。`first` 只保留 S1 前缀和四路首工具。每个成功单元保留准备、服务清理、VMM 读回、原始时间点、结果和 RAM 复核。
- 两个 K0 微测完成后，调度器在第二个单元释放完毕时停止，原退出码 143。`lock.json`、`meta/pre-zero/` 保存切换前的锁和脚本。复核锁差异仅为两份执行与核验脚本及显式等待选项。无在途单元或被丢弃的慢样本。原目录继续按 `lock-zero.json` 运行。

[标准宿主输入核验](../scripts/after.py)先检查 `lock-zero.json` 自身的固定摘要。只有[三份已结束的计划](../../REFERENCES.md#已结束的计划)在工作树缺失时，才使用 K 批次 `locked-inputs/improvements/standard-kvm/` 下的同名文件。每份仍按原锁逐字节计算并比对 SHA-256。工作树中同名文件发生变化、冻结副本缺失或摘要不符都会导致核验失败。冻结图仍从工作树读取。[文件夹具](../../../evaluation/checkpoint/files/fixture.c)在新路径与原锁校验。旧锁列出的已退役宿主工具逐一核对 K 批次的 `locked-inputs` 原文，新批次只记录仍在用的源码。[配对配置](../scripts/paired.py)和[调用追踪](../../../evaluation/checkpoint/probes/kvm_trace.py)均按实际路径记录摘要。

## 复算命令

在原测量机的仓库根执行。使用同一份 K 锁和[换核复算器](../scripts/compare.py)，核对原始回执、顺序、构建和功能，重算七项主指标与十九项成本。K 的[逐次计时](baseline.csv)及[三组比较](after/comparison.csv)保留在当前目录。其余按当时提交逐表比较，含筛选失败和末轮慢样本。

~~~bash
set -euo pipefail
K=/data/idax-standard-kvm-IHCqR5Uo
D=/data/idax-standard-after-FmJcydC0
out=$(mktemp -d)
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.compare "$D" "$K" "$out/tables"
test "$(find "$out/tables" -name '*.csv' | wc -l)" -eq 15
cmp improvements/standard-kvm/results/after/comparison.csv "$out/tables/comparison.csv"
for file in "$out"/tables/*.csv; do
    git show "9838113c:improvements/standard-kvm/results/after/${file##*/}" | cmp "$file" -
done
sudo -n rm "$out"/tables/*.csv
sudo -n rmdir "$out/tables"
rmdir "$out"
~~~

独立还原 K 的八张表时，用原批次 `locked-inputs` 和 `delivery` 建临时目录，在其中校验当时的 `SHA256SUMS`。完整命令见 `git show 9838113c:improvements/standard-kvm/results/AFTER.md` 的「离线复算」末段。该命令还依赖当时的脚本相对路径，应在 `74da178f` 的独立临时工作树中执行。其他历史输入与计时的查询方法见[筛选资料](ACCEPTANCE.md#历史筛选资料)。

## 参考审核与失败记录

上游清单首次查询遇到 EOF。重试所得原始 manifest SHA-256 为 `c05101ef7105599eca1b7d15279a2928ac5453876cd2b83008deb9165d752655`，与 task、已有夹具说明的镜像一致。单独取远端配置 blob 时连接重置。已有 image-config.json 的任务标签和环境可核验。本地底稿 `base.ext4` 的 SHA-256 为 `64c8dac84e6667ee558b921a30c87e608f7ac8b05e8a74578c9eaff229675b07`。以 ro,noload 挂载它，与本地实际运行镜像展开后的文件逐项比对 196,554 个条目，排除 lost+found。普通文件逐字节摘要、权限和属主、链接与目录检查通过。未重新下载上游各层或声称本地单层封装与上游清单相同。

镜像内 /testbed 提交 `45c0a114e2b7b27b83c9618bc05b36afac82183c`，树 `7ac08be3eedce4cec37be5e6bec7835654ec3815`。工具为 Bash 5.1.16、timeout 8.32、Git 2.34.1、默认 Python 3.11.5、testbed Python 3.10.15、NumPy 1.23.0、pandas 1.5.3、pytest 7.4.0、Xarray 2022.6.1.dev78+g45c0a114。保留默认 Python 缺 NumPy、探查不存在的 Conda 路径等原始行为。工具命令中的绝对路径按原样执行。

在无网络、无宿主挂载的本地 Docker 容器中运行原始 TSV，以两份私有临时镜像分叉，生成独立参考。删除子镜像时 Docker 已一并删除无标签的父镜像，再删父镜像返回不存在。复核均已释放。[转换脚本](../scripts/reference.py)与原采样核对 104 个返回码和 22 个 pytest 汇总，固定七份终态 diff。只把脚本本来的 pytest 用时和 TestDataset 实例的临时地址规范化。九次 pytest 非零是轨迹中的真实结果。终态各自最后一次聚焦测试如下，各分支的用例集合不同。

| 分支 | diff SHA-256 前 16 位 | 通过 | 失败 |
| --- | --- | ---: | ---: |
| backbone | ca41c70724c2ce36 | 129 | 1 |
| early_1 | 452963737ff3dc59 | 7 | 0 |
| early_2 | a56b4df23ea7b095 | 2 | 0 |
| early_3 | f9ab71c6116030a1 | 2 | 0 |
| late_1 | dfbb3666d82566f2 | 3 | 1 |
| late_2 | 90a26991720cceaa | 25 | 0 |
| late_3 | dafccacc600749a1 | 77 | 0 |

普通 A 的验证过程单列，未进入 K 性能表。

1. `A` 准备失败，服务降权后不能穿过用户持有的 0700 批次根。保留原权限，只将本批根改为 root 持有。清理回执未见残留。
2. `A1` 停在第 7 个工具。trace_index_state/001 的 find 遍历根文件系统。容器返回 1，A 与原采样返回 0，反馈内容一致。`A2` 停在第 8 个工具。trace_index_state/002 中 cat 管道在 head 取完前缀后返回 141，输出与原采样返回 0 时一致。
3. [历史 AgentENV](../../../moti/results/exp3-RL-fork/xarray-6992/agentenv-balloon-off/bpo/summary.md)和[历史增量 DAX](../../../moti/results/exp3-RL-fork/xarray-6992/trenvx/bpo/summary.md)已分别记录 find 的 0、1 以及两处 head 管道的 0、141。只为这三处预先登记逐条返回码与相应反馈摘要的完整配对。early_1_inspect/004 是第二处管道。禁止任意互换输出或修改退出码，shell 的 pipefail 始终有效。逐次返回可在原提交的 `results/xarray.csv` 核对。所有聚焦测试和其他命令维持单一预期。
4. `A3` 是唯一完整 A，104 条动作、7 份 diff、两次保存、八次派生、九次退出和两个根释放全部通过。A1 和 A2 均在首个差异时停止，释放运行层和准备缓存。独立参考和 A 通过后才开始 K。
