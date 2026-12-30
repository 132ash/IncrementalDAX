# Maven · Log4j2 三策略回放

[采样序列](../../workloads/trajectories/maven/tdBcsxQa/) · [自然图与受控树](../../workloads/graphs/rollout/maven/) · [按实测组合导出](../../workloads/trajectories/README.md#离线核验和导出)

本文保留两批 Maven 的原始方法与结果。**新登记**由 Codex 根据完整轨迹、依赖写入和后继重读设计三图，按[四路共用轨迹](../../workloads/SAMPLING.md#新三图共用轨迹)采集，依次为 BPO、PaTR、TVCache。每图 S、D、I 各回放一次，不跑页级诊断或单独后缀。以下八路和双轮结果仅适用于对应历史批次。

[早晚分叉对照 nZFxdK9O](batches/nZFxdK9O/ACCEPTANCE.md) · [交互树](batches/nZFxdK9O/rollout/tree.html) · [派生与重建](../../workloads/SAMPLING.md#从准备到交付的八路分叉) · [单图执行与复算](../../workloads/REPLAY.md#单独比较-maven-tvcache)

`nZFxdK9O` 在第 4 步分开准备路线，在第 19、20 步分开编译后的排查，再在第 28 至 30 步分开交付前的验证。八路来自同一条实采 t4 的受控选择。下文三策略数据属于先前的独立批次。

[Maven 结果与首差](batches/tdBcsxQa/ANALYSIS.md) · [分叉后重复文件页](batches/tdBcsxQa/PAGE_CACHE.md) · [数据](batches/tdBcsxQa/rollout/) · [下一步](../NEXT.md) · [迁移验收](../../archive/test1-e2e.md) · [公共工具](../../README.md)

[主实验](../README.md)的 Maven 批次 `tdBcsxQa` 让八条独立路径、主干与分支、四代搜索分别完成 Log4j2 的离线构建和日志脚本交付。问题是同一张图由不同系统执行时，保存多少 RAM，分叉后重用了多少物理文件页，整组峰值、内存积分和耗时怎样变化。

**本次六对整图中，IDAX 的峰值相对 S 下降 12.41% 至 17.93%，相对 D 下降 6.69% 至 13.97%。** 两轮结果仅覆盖这三张图。TVCache 的天然共享为零，系统对照用经八路重放确认的受控树。S 和 D 是同栈代理。详见[归因与证据边界](batches/tdBcsxQa/ANALYSIS.md#峰值在分叉前还是分叉后)。

## 按手中材料选择入口

| 已有材料 | 可以做什么 | 需要的环境 |
| --- | --- | --- |
| 当前仓库 | `evaluation/run.sh e2e verify maven` 分别核对三图批和早晚分叉批的公开表、图关系、前缀深度、峰值区间和变化幅度 | Python 标准库 |
| 原始实验机的采样与系统回执 | [复算八张原表和仓内摘要](batches/tdBcsxQa/ANALYSIS.md#复算清理与保留决定) | 离线、免交互 sudo，复算无需启动 VM |
| 经核验的冻结包 | [新建同图系统实验](#从冻结包运行) | 本地镜像、KVM、ublk、cgroup v2、clear 安装 |
| 新问题或新的独立批次 | [登记并采集](#独立采集) | 上游 A、隔离的采样客户端和 EPCC 凭据 |

所有命令从仓库根执行。`B` 是采样批次，`D` 是系统批次。所有运行目录使用仓外绝对路径。重复核账、结果复算和再次启动 VM 分开操作，避免覆盖失败证据。

## 从冻结包运行

本次分发物为 `maven-three-replay-tdBcsxQa.tar.gz`，SHA-256 见下。包内有 `frozen/` 下的三张图和固定输入，以及 `audit/` 下的 `manifest.csv`、`control.json`、`jvm.json`、`space.json`。包中含实际工具命令，保留在仓外。系统机不需要采样账本或模型服务。先按[构建指引](../../setup/README.md)准备镜像和安装，再将 `PACK` 设为分发包的实际路径。

~~~bash
set -euo pipefail
umask 077
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
printf '%s  %s\n' 4a8063cea6a730e45d86a47dc659d650be64f3af701637006cad7816c78105a5 "$PACK" | sha256sum -c -
D=$(mktemp -d /data/idax-maven-system-XXXXXXXX)
tar -xzf "$PACK" -C "$D"
evaluation/run.sh e2e "$D" tree "$D/tree.html"
evaluation/run.sh e2e "$D" prepare maven
evaluation/run.sh e2e "$D" run "$D/report"
~~~

`prepare` 核对本批范围、复制已安装构建的清单、初始化 seed 并制备同一只读镜像后备。`run` 按图执行 S、D、I 的独立页诊断，核验后执行两轮反序无探针计时。每组零模型等待，单 VM 为 1 vCPU、4 GiB，组上限 12 GiB，无交换。每次真实保存都核对父退出、持久化边界、隔离和清理。分歧时保留首差与 `status.csv`。重算使用新输出目录。

~~~bash
evaluation/run.sh e2e "$D" report "$D/recomputed"
sudo -n diff -qr "$D/report" "$D/recomputed"
~~~

| 组 | 回放参数 | 用来回答的问题 |
| --- | --- | --- |
| S | `S` | 只共享基础镜像的 TrEnv-X 同栈代理 |
| D | `S --clear-cache` | 每次保存前，清除可回收 guest 普通文件页对镜像和后继重读的影响 |
| I | `C --handoff indexed` | IDAX 用索引交接和按需映射同版文件页的效果 |

D 的清除发生在一致性确认后、导出 RAM 前。写回文件与清除驻留页是不同操作。对照约束见[回放方法](../../workloads/REPLAY.md#正式系统对照)。

## 独立采集

1. 历史批 `tdBcsxQa` 使用 `--pilot maven`、EPCC `deepseek-v4-flash`、思考开启、请求 `high`、`native-rollout-v2` 和 `maven-frontier-v1`。上游 A 为 2 vCPU、8 GiB。旧登记只读核验。[后续三图](../../workloads/SAMPLING.md#新三图共用轨迹)每台 1 vCPU、4 GiB。现有 `shared-rollout-v1` 自动调度尚不支持由 Codex 指定分叉。以下为历史复算。
2. 按[离线核验与冻结](../../workloads/SAMPLING.md#离线核验与冻结)移除凭据，核对三份原始回执。TVCache 对完整操作与反馈精确合并。BPO 与 PaTR 各有独立父链、反馈和剪枝记录。自然图系统测试用 `D="$B"`。
3. 仅复现本例的树形干预时，按[Maven 前缀验证](../../workloads/SAMPLING.md#从同批-tvcache-构造多深度受控前缀)准备独立的 A，执行 `prefix-run`。命令核对八路并单独导出受控图及 JVM、空间记录。用 `D="$B/controlled"` 运行上节的制备与系统步骤。该变换依赖本批任务结构，新轨迹若不满足条件，应保留自然图和失败原因。

## 如何读数据

- [原始采样](batches/tdBcsxQa/rollout/sampling.csv)与[系统清单](batches/tdBcsxQa/rollout/status.csv)按图名关联。仅 TVCache 的摘要不同，[树结构](batches/tdBcsxQa/rollout/tree.csv)对应系统图。
- [计时](batches/tdBcsxQa/rollout/cost.csv)、[配对变化](batches/tdBcsxQa/rollout/effects.csv)和[各次保存](batches/tdBcsxQa/rollout/saves.csv)按图、轮次和组读取。先按 `solo` 分开整图和独跑，再比较同图同轮次。变化率为 `100 × (I / 基线 − 1)`。
- [页诊断](batches/tdBcsxQa/rollout/diagnostics.csv)、[版本](batches/tdBcsxQa/rollout/versions.csv)、[操作](batches/tdBcsxQa/rollout/operations.csv)和[配对峰值](batches/tdBcsxQa/rollout/sharing-peaks.csv)来自带探针的独立运行。[同点对照](batches/tdBcsxQa/rollout/shared-at-peak.csv)与[整图峰值时间区间](batches/tdBcsxQa/rollout/peak-timing.csv)分别回答物理副本和时序问题。各表单位见列名，页为 4 KiB，时间区间以回放开始为零点。

[主表摘要](batches/tdBcsxQa/rollout/SHA256SUMS)和[文件页摘要](batches/tdBcsxQa/cache/SHA256SUMS)分别核对。复算详见[文件页验收](batches/tdBcsxQa/ACCEPTANCE.md)。Maven 的[分析脚本](scripts/)和[回归](tests/)由各批共用，下一批另建 `maven/batches/<批次>/`，参见[目录约束](../AGENTS.md)。
