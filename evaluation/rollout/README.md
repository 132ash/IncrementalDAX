# 用同一份冻结轨迹比较 AgentENV 和 IDAX

[三任务实验入口](../README.md)使用 AgentENV 采样。[零驻留四组实验](../ablation/README.md)复用冻结图，在 A、A-drop、S 和 C 上分别执行。正式四路回放不注入模型等待。以下通用工具还可导入已有 Bash 轨迹，默认保留录制等待。回放无需模型密钥。

## 入口与目录

从仓库根执行下列命令，追加 `--help` 查看参数。回放与诊断都不调用模型。

| 用途 | 入口 |
| --- | --- |
| 四组实测和批量审计 | [运行步骤](../README.md#四组零驻留回放) · [执行器](../ablation/run.py) · [逐项审计](../ablation/audit.py) |
| 按任务预建两端镜像 | `python3 -m evaluation.rollout.prepare_images --target TARGET --task TASK`，加 `--check` 只核对 |
| 规划、参考复验、批量回放 | [run_evaluation_matrix.py](../AgentSandboxBench/scripts/run_evaluation_matrix.py) |
| 对比采样和回放，定位首个偏离 | `python3 -m evaluation.rollout.capture_report` |
| 检查快照、隔离、恢复与取消 | `python3 -m evaluation.rollout.snapshot_acceptance` |
| 测量持久 Bash、代理及观测开销 | `python3 -m evaluation.rollout.overhead` |
| 审计回执、导出配对结果 | [export_paper_artifacts.py](../AgentSandboxBench/scripts/export_paper_artifacts.py) |

- [backends.py](backends.py) 定义四组配置及历史后端 B。[matrix.py](matrix.py) 构造运行计划，[comparison.py](comparison.py) 配对结果。
- [events.py](events.py) 读写并校验[冻结轨迹](trace.schema.json)。[feedback_policy.py](feedback_policy.py) 定义反馈比对规则。
- [replay/](replay/) 负责[单组回放](replay/engine.py)、[混合组调度](replay/cluster.py)、[TVCache](replay/tvcache.py) 和[缓存对照](replay/cache_control.py)。
- [runtime.py](runtime.py) 管理 VM 与快照句柄。[vm/](vm/) 包含运行配置、宿主通信、guest 控制器、I/O 核验与诊断参数。

## 先在无密钥环境检查

[离线夹具](../workloads/campaigns/offline-smoke/campaign.json)包含一个父分支和两个孩子。两个孩子从同一快照恢复，检查目录、变量、文件读取位置及写入隔离。此夹具只验证执行与观测流程。

在仓库根使用 Python 3.11 或更高版本。矩阵默认只规划。离线测试需要 NumPy、Matplotlib 和[采样器依赖](../workloads/requirements.txt)。

```bash
campaign=evaluation/workloads/campaigns/offline-smoke/campaign.json
matrix=evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py
python3 "$matrix" --campaign "$campaign" --output evaluation/.artifacts/plan
bash evaluation/AgentSandboxBench/scripts/check-platform-offline.sh
python3 -m pytest -q evaluation/workloads/tools/tests
python3 evaluation/workloads/tools/validate_workloads.py --strict --all
```

`plan.json` 默认每轮包含 A、C 两项。四次模型等待为 3、2、7、5 秒，累计 17 秒，理想关键路径 12 秒。真实工具、启动、恢复和清理另计。末轮没有工具时也等待。历史 `--workloads` 入口只供 v1 回归。

## 准备 VM 和构建

[四组正式回放](../README.md#四组零驻留回放)使用独立的 `build/fair/` 构建、镜像与启动参数。下方手工构建和通用夹具命令用于采样及常规测试。

| 后端 | 构建 | 用途 |
| --- | --- | --- |
| A · `agentenv-upstream` | `upstream` | 原版 AgentENV、OverlayBD 和配套内核、VMM、tools |
| A-drop · `agentenv-drop` | `upstream` | 使用 A 的预制镜像，保存前在目标 guest 同步并回收干净文件页 |
| S · `idax-static` | `integrated` | 公平消融与 C 共同封层，只有初始基底允许 DAX 映射，关闭主动交接 |
| B · `idax-kernel` | `upstream` + C 的 guest 内核 | 保留上游服务、OverlayBD、VMM 和 tools。单独记录组合构建身份，暂缓测试 |
| C · `idax-full` | `integrated` | 完整 IDAX 根盘和 Rust broker，要求宿主支持 KVM 来源映射 |

硬件和工具链见[构建指南](../../docs/implementation/03-build-and-environment.md)。使用具备 KVM、ublk、cgroup v2 和管理员权限的专用 x86-64 主机。物理页校准还需访问 pagemap。存储持久性校验需要 strace。每次运行预留至少 20 GiB，此外还要给镜像、转换和 VM 私有层留空间。

```bash
bash IDAX_sandbox/scripts/build.sh --flavor all
python3 IDAX_sandbox/scripts/configure.py --backend agentenv-upstream
python3 IDAX_sandbox/scripts/configure.py --backend idax-full
```

配置生成便于手工检查。矩阵会按构建清单生成独占的运行配置，拒绝其他模式的二进制路径、缓存或快照。上游构建与集成构建使用各自的 Cargo target。构建和运行不会导入开发者本地的上游工作树。

## 运行与复查

需要其他工作盘时，可在 target 中同时指定 `runtime_root` 和 `image_cache_root` 两个绝对路径。它们必须位于同一挂载点，供镜像缓存使用硬链接。服务进程会降低权限，父目录要允许项目所属组逐级穿过。可用该组所有、权限为 `0710` 的专用父目录。采样与参考复验使用同一份 target。输出可独立存放，输出盘与运行盘均检查余量。跨主机或跨设备的结果不参与配对。

夹具需要含 Bash 和 Python 的固定 Xarray OCI 镜像，默认读取 `localhost:15000/idax/xarray-6992`。已有同一镜像的镜像站可在 target 的 `images.offline-smoke` 中指定 `source_digest` 和带 manifest digest 的 `reference`。镜像缺失时先准备对应的本地资产。运行期使用 AgentENV 的网络策略关闭任务对外访问。请勿将密钥放入 target。

下例为双组自然缓存流程。四组实测通过 `host_cache_policy=zero-residency-v1` 单独标记，`cold=false` 只表示没有执行全机 drop。每次计时前逐文件检查，独立保存与运行 ID 绑定的 `pre-run-backing-residency.json`。

下例假定已有本地镜像和 registry 配置。每个根 VM 都由 `start --cold` 创建，分支从真实快照恢复。保留宿主页缓存的自然状态，`drop_host_caches=false` 不保证镜像页已驻留。实机主测将 target 的 `require_prepared` 设为 true，在采样前独立准备两端镜像。下面的离线夹具允许按需准备。配置和输出目录必须在服务进程可遍历的路径中。

```bash
mkdir -p evaluation/.artifacts
target=evaluation/.artifacts/target.json
printf '{"regctl_config":"%s/IDAX_sandbox/runtime/regctl.json","drop_host_caches":false,"a_direct_io":false,"a_damon":true}\n' "$PWD" > "$target"
sudo -n /usr/bin/python3 "$matrix" --campaign "$campaign" --target "$target" \
  --execute --output evaluation/.artifacts/recorded-01
sudo -n /usr/bin/python3 -m evaluation.rollout.snapshot_acceptance \
  --target "$target" --output evaluation/.artifacts/continuity-01
python3 evaluation/AgentSandboxBench/scripts/export_paper_artifacts.py \
  --results evaluation/.artifacts/recorded-01 --output evaluation/.artifacts/tables-01 --audit
```

- `--reference` 强制使用 A、录制等待和终态验收。在线采样须另行提供密钥并显式启用，详见[任务和采样说明](../workloads/README.md)。
- `--wait` 支持 `recorded`、`zero`、`request-only`、`scaled:0.5`、`fixed:4`。固定等待按轮注入。工具内的 sleep 原样执行。
- 真实采样的双端矩阵默认两轮，依次执行 A→C 和 C→A。单端与离线夹具默认一轮。`--backends agentenv-upstream` 或 `--backends idax-full` 可指定单个后端。`--memory-cap-gib` 限制被测 cgroup 内存并关闭其 swap。
- v2 采样和回放每 2 小时为本次仍在使用的 VM 续期至 4 小时，包含等待模型的时段。正常结束时立即回收。控制器意外退出后不再续期，VM 到期由 AgentENV 处理。
- `--monitor-profile off` 关闭可选采集，`light` 为主测量，`calibrated` 增加阶段 PFN 校准，`audit` 额外收集可用的页链证据。默认开启终验，仅计时可传 `--no-verify`。校准与性能分开统计。
- 仅确定性独立组可用 `--tvcache`。冻结前声明 `cache_policy.deterministic=true`，按需要设 `min_replay_ns` 及 `max_outputs`。缓存以组和完整调用历史隔离，轮末保存状态，部分命中时从最近的轮末快照重做缺失工具。缓存命中同样检查观测。
- `--resume` 会核对稳定输入和清理凭据。使用 `--retry-failed` 重试已清理的失败尝试，原记录继续保留。遇到未确认的写操作或请求须先检查私有记录。

## 调整 A 的读取与回收策略

四组消融锁定读写层直接 I/O 和 DAMON，拒绝额外覆盖。以下通用设置仅控制采样与普通矩阵中的 A。可在采样、夹具录制和矩阵命令中指定。配置按命令行、target 的 `backends.agentenv-upstream`、target 顶层、默认值的顺序取值。JSON 必须使用布尔值。只运行 C 时请省略这两个命令行选项。

| 参数 | JSON 默认值 | 生效范围 |
| --- | --- | --- |
| `--a-direct-io off` 或 `on` | `"a_direct_io": false` | 上游 OverlayBD 根盘只读下层的 `ioEngine` 分别为 0 或 2。可写 upper 始终使用缓冲 I/O |
| `--a-damon on` 或 `off` | `"a_damon": true` | 默认沿用上游 guest DAMON 回收设置。关闭时只改变启用标志 |

例如，在新目录运行 A/C 夹具，同时将 A 切换为下层直接读并关闭 DAMON。若要区分两个因素的影响，分别只传入一个开关。

```bash
sudo -n /usr/bin/python3 "$matrix" --campaign "$campaign" --target "$target" \
  --a-direct-io on --a-damon off --execute --output evaluation/.artifacts/direct-01
```

A 的服务启动时会重建全局配置。[启动脚本](vm/upstream_io.py)在原版 ublk 守护进程加载之前切换根盘下层读模式，保留上游二进制。检查结果中的 `effective.lower_direct_io`、`effective.upper_direct_io` 和 `effective.damon`。A 即使开启下层直接读，`body_direct_io` 仍为 `false`。该开关也不改变 VMM 的缓存模式或持久化语义。

通用夹具的 C 使用正文直接 I/O 和 Writeback，核对持久 FLUSH，关闭 DAMON。集成 tools 对两个 virtio 盘设置 128 KiB 预读，并设置 `vm.percpu_pagelist_high_fraction=128`。实测值见 `guest_capabilities`。

## 从上游 VM 重新录制

[固定回复采集](../workloads/tools/record_offline_smoke.py)调用与在线采样相同的组调度和事件写入逻辑。控制器在本地等待 3、2、7、5 秒并生成四次固定回复。A 实际执行指令、检查 setup、恢复和终验。新文件的 source 仍为 `fixture`，等待包含定时器唤醒误差，服务商请求数为 0。使用新的私有输出目录，采集脚本需要 workloads 的 Python 依赖。

```bash
capture=evaluation/.artifacts/captured-01
sudo -n /usr/bin/python3 evaluation/workloads/tools/record_offline_smoke.py \
  --target "$target" --output "$capture"
sudo -n /usr/bin/python3 "$matrix" --campaign "$capture/frozen/campaign.json" \
  --target "$target" --execute --output "$capture/matrix"
sudo -n /usr/bin/python3 -m evaluation.rollout.overhead \
  --target "$target" --output evaluation/.artifacts/overhead-01
sudo -n /usr/bin/python3 evaluation/AgentSandboxBench/tests/native_disk_failure.py \
  --target "$target" --output evaluation/.artifacts/disk-guard-01
```

快照、开销和磁盘不足检查共用[诊断参数](vm/diagnostics.py)，始终保留宿主页缓存。开销测试分别测量 ping、空命令、64 B 和 64 KiB 输出。每组默认预热 4 次，每项记录 32 个观测值。磁盘测试在已有 VM 和快照的情况下模拟剩余空间跌破保留值，命令成功表示中断和回收都符合预期。

## 混合组与缓存对照

[到达表示例](../workloads/campaigns/offline-mix.json)明确使用合成到达，组合两个已有组。路径相对到达表，按 `arrival_ns` 排序。每个组保留内部到达间隔和释放依赖。任务比例按组计，排队时间、活跃组数和物理 VM 数分别记录。不能混合真实采样与夹具，同一组不可重复引用。

```bash
base=evaluation/workloads/campaigns
sudo -n /usr/bin/python3 "$matrix" --cluster-mix "$base/offline-mix.json" \
  --target "$target" --execute --output evaluation/.artifacts/mixed-01
cold="$base/offline-cold/campaign.json"
sudo -n /usr/bin/python3 "$matrix" --campaign "$cold" --target "$target" \
  --execute --tvcache --output evaluation/.artifacts/cache-01
sudo -n /usr/bin/python3 "$matrix" --campaign "$cold" --target "$target" \
  --execute --tvcache --tvcache-control evaluation/.artifacts/cache-01/attempt-0001/result.json \
  --output evaluation/.artifacts/cache-control-01
```

去掉两个缓存开关，在新目录运行同一条独立组即可取得关闭缓存的结果。常规缓存按实际完成的历史决策。真实采样的 `allowed_commands` 必须事先登记。控制轮额外固定命中来源、捕获和恢复决定，并将来源事件加入依赖。无法重现的决定会令该路径失败。控制轮单独分组，不能据此估计自然命中率。

## 读结果

[格式定义](trace.schema.json)覆盖清单和事件的结构，[状态机](events.py)另外核对依赖、工具 ID、预算、父轮、快照所有权及释放。命令只在 VM 执行。回放只读取清单和 JSONL，不读取历史轨迹附表或模型会话。原始时间和观测保留在采样侧，每次回放记录独立 `run_id` 与事件结果。

`matrix.json` 保留尝试账本，`attempt-*/result.json` 记录首个偏离、受影响路径、核验得分、时间、资源和清理证据。失败、未判分和零分分别处理。每轮原生资源仅在所属运行目录下使用。发布时使用审查后的摘要，不发布私有会话、句柄、运行日志和镜像。

比较内存前先看实际并发 `peak_live` 和 `pre_run_backing_by_kind`。后者按设备和 inode 去重，将 `overlaybd.commit`、原生基底（`base.data`、`base.index`、`root.nodes`）和其他共享文件分开，给出页对齐容量与已驻留字节。IDAX 的转换输入可以完全驻留，其原生基底仍只有部分驻留。保留宿主缓存并不保证各次起点一致。旧结果只有总数时，按 `prepared-cache.json` 和 `pre-run-backing-residency.json` 复查。宿主 cgroup 峰值与阶段 PFN 去重结果分列，不直接相加。

共享宿主可能在回收后立刻复用同名 ublk 设备。准备和测量都在 VM 存活时记录磁盘的 `diskseq`。若清理时节点仍在，只有读到的序列号与该名称的所有已知代次都不同，且历次观测均有效，才记入 `ublk_reused`。序列号相同或缺失都保留在 `ublk` 并判清理失败。不要按名称手工删除设备。

`paired.csv` 仅比较 A→C 的整体系统差异。共同输入、A 的两个开关、重复编号、等待、资源、冷暖、观测和验证条件须匹配。保留排除原因，未观测量留空，夹具数据从正式图中排除。

## 四路离线前缀共享

[统一命令](../run.sh)将[逐路采样](../workloads/tools/sampling.py)、[前缀选择](history.py)、[离线编译](offline_prefix.py)、[回放调度](replay/engine.py)和[配对审计](dag_report.py)串联起来。原始树见[采样记录](../../docs/evaluation/archive/2026-12-14/RESULTS.md#正式组的实际前缀)，运行 ID 见[逐次明细](../../docs/evaluation/results/fair-metrics.csv)。


### 逐条采样并构建前缀树

1. **采第 1 条。** 使用原始题面与任务质量指引，从冷启动运行到模型自然停止，完成终验、记录轨迹并回收沙箱。用这条真实轨迹建立初始前缀树。
2. **依次采第 2、3、4 条。** 每次从本组已完成的路径中选一条作为参考，选取从开头连续、可重复执行的若干完整轮次。优先覆盖不同子树和不同深度。将这段工具命令作为开场指引，记下参考路径和期望复用的轮数。不向模型透露参考路径的后缀、推理内容、工具输出或终验结果，也不按成绩选择参考路径。
3. **每条路径独立执行。** 新建会话和冷启动沙箱，模型重新发出命令并读取本次实际反馈。到达参考前缀末尾后自行求解。若模型提前偏离或反馈不同，按实际分歧位置记录。每条完成后再更新树并选择下一条的参考前缀。解题质量优先，不为凑出分叉而强制执行无关操作。
4. **冻结后编译。** 保留四条完整轨迹，逐轮核对允许共享的命令和实际反馈。记录每条路径的实际匹配深度、分叉位置及其子路径。只有在不同深度出现分叉，才说明这组轨迹覆盖了多层分叉。若只有一次分叉，按实际形状报告。

例如，第 1 条得到 `A B C D E`。第 2 条参考第 1 条的 `A B` 后走向 `F G H`。第 3 条参考第 1 条的 `A B C D`，第 4 条参考第 2 条的 `A B F`。每个字母代表一个完整工具轮次。若实际执行与反馈匹配，TVCache 的回放图如下。

```text
A ─ B ─┬─ C ─ D ─┬─ E       轨迹 1
       │         └─ I       轨迹 3
       └─ F ─────┬─ G ─ H   轨迹 2
                 └─ J ─ K   轨迹 4
```

TVCache 在 B、D、F 之后各做一次 checkpoint，各保留一路原 VM、恢复一路子 VM。GRPO 从四个独立根开始，重复执行所有相同命令。**逐条采样的先后关系只用于生成轨迹。** 回放时将四条路径作为同一组提交，保留模型请求事件和原始等待记录供审计，去掉模型等待和因等待前一条采完而产生的排队时间。两端使用相同的到达安排和执行图。

这里的独立性指会话和沙箱状态隔离。历史前缀引导使轨迹在统计上相关，适合比较相同工作负载的系统开销，不能用来估计无引导 GRPO 的解题分布或线上自然缓存命中率。

### 采样时怎样选参考路径

`--history-guide` 只用于单组 `cold-grpo`。采集程序在每路终验和回收后更新本组的候选前缀。使用原题、检出和质量指引，**首路没有任何指定命令**。后续路径的系统消息只附加选中轮次的命令，按轮组成 JSON 数组，保留换行与同轮多次调用。模型自行发出工具调用，采样器只执行真实回复。新会话不接收其他路径的响应、工具结果、后缀和验收信息。

- 选择器依次读取已自然结束路径开头的可复用轮次。第 2 路取首条候选长度的三分之一向下取整，有候选时至少一轮。随后对所有候选切点，优先选实际匹配路径较少的子树，降低重复选中同一来源的优先级，再优先采用较少使用的深度，最后倾向更深的可复用轮次。HF 和早期 Xarray 排查组使用 `subtrees-v1`。C4 和后续 Xarray 采样使用 `subtrees-v2`，第 4 路在有其他候选时先排除第 3 路使用过的来源，同等情况下优先较少被参考的来源。最后按采样顺序打破平局。没有可用前缀时让模型独立探索。全程不读取任务分数。
- `ARRIVE.payload.reference` 保存来源 `source_branch_id`、期望轮数 `turns` 和按轮命令摘要 `prefix_sha256`。首路来源为空且长度为 0。每路记录自己的 `system_id`。事件录制时间保留真实先后顺序，回放到达时间统一为 0，四个根无跨路径依赖，VM 上限保留为 4。
- 一轮从 `MODEL_WAIT` 到 `TURN_END`。未完整提交、不可继续、超时、非零退出、信号、命令输出或模型可见反馈截断、缺少状态证据时停止扩展。保守过滤明显的解答写入、后台服务、计时和随机命令。可复现的准备工作可以包含复制离线资源。新版对单个 Python here-document 中的比较运算符与 Shell 输出重定向分别判断。冻结清单保留选择器版本，编译器按对应规则检查。命令筛选是针对这三项任务的启发式，不能证明任意程序的确定性。
- [持久 Bash](vm/guest_shell.py) 在无活动子进程时为命令记录工作目录和 Shell 选项摘要。目录取命令结束时的实际目录，选项为进入该条命令时的 errexit、nounset、pipefail。它与相同初始镜像、输入、累计命令、退出状态及反馈共同提供可观测状态证据，无法证明任意文件、环境变量和 VM 内存逐字节相同。

### 三种执行图

| 策略 | 采样 | 回放 |
| --- | --- | --- |
| GRPO | 4 个独立冷启动，组内按序参考历史前缀 | 4 路同时到达，各自启动 VM，所有工具均重复执行 |
| BPO | 1 条主干在第 2 个完整工具轮末保存 VM 和对话，主干终验并回收后从同一位置独立续采 3 路 | 主干执行至回收，随后并发恢复 3 路。每路独立终验，最后释放快照 |
| 离线 TVCache | 完全复用同任务 GRPO 组 | 预先查看整组，按实测前缀构造树。每处分歧前保存一次，原 VM 继续一路，其他子树代表从快照恢复，各子树可再次分叉 |

[BPO 原论文](https://arxiv.org/abs/2607.14171)按主干决策熵自适应选点，使用兄弟分支回报估计逐步优势。本实验只保留主干及条件续采的系统操作。`--dag-guide` 使用 [dag4.json](../workloads/profiles/v2/dag4.json) 的两轮准备命令指引，固定在第 2 轮末切分，不估计策略熵、计算优势或训练模型。若主干提前结束，不能凭空补足分支。恢复使用切点的消息副本和对应快照，主干切点后的回复与终验不会进入子会话。

`--from-guide` 对历史模式检查来源已先完成、轮数合法、命令摘要吻合。编译时按原始命令和顺序、超时设置、退出状态、输出长度与摘要、模型反馈摘要和 Shell 状态逐层分组。参考轮数只表示引导意图，允许实际提前分歧、自然延长或匹配另一条路径，分歧后绝不因后续命令相同而重新合并。未匹配首轮的路径使用单独冷根。派生清单中的 `offline_prefix` 记录来源哈希、每路匹配深度、根分组、每次切分和减少的工具次数。历史静态指引与显式白名单入口保留用于复查旧输入。

共享边上只执行代表路径的工具。各路的请求事件完整保留在图上，包括最终无工具的回答。正式运行统一将每次等待设为 0。下一轮依赖上一轮的工具提交，恢复依赖相应快照。共享阶段若回放的反馈或状态不同，相关子树不能继续使用该结果。普通私有工具单列文本变化，核对退出码、信号、超时和每路终验。两端独立执行所有生命周期操作。系统比较以同策略配对为准，BPO 与 GRPO 的轨迹和调度均有差异。

## 核对真实采样和回放

默认直接运行 A/C。每条路径从 MODEL_WAIT 取得决策等待，同轮 TOOL 按原顺序执行。JSONL 导入时保留输入的 `wait_ns`，缺失时取零。记录时间抖动单列，不会再睡一次工具执行时间。

| 读数 | 含义 |
| --- | --- |
| `matrices[].system` | 完整配对组的两端均值和变化百分比。吞吐按完成路径数除以整组平均墙钟换算。未配平、截断、运行故障和不一致均列出排除理由 |
| `timing.peak_by_kind` | 采样及回放的推理等待、工具执行、验收、恢复并发峰值。不同后端的执行速度可能改变重叠时段 |
| `capture.strategy_covered`、`capture.groups.<组>.coverage` | 核对实际执行的采样策略，列出工具、分叉点、剪枝、阶段探测、UCT 选择、回传和终止原因。缺少样本、有效判分或预期的分叉时查看 `gaps`。已验收的零分也计入覆盖 |
| `provider`、`limits`、`capture.model` | 采样端模型设置、批次和路径上限、实际请求数、回复 token 峰值及结束原因。结合 `coverage.terminal_reasons` 区分模型停止、策略深度和本地截断 |
| `planned_tools`、`returned_tools` | 计划和返回的工具次数，共享前缀计一次 |
| `tool_check=execution` | 在线或导入轨迹比较退出码、信号和超时。普通非零退出按采录值判断。退出码改变仍继续执行，最终标记偏离。超时、意外信号或会话丢失停止相关路径 |
| `different_tool_ids`、`strict_equivalent` | 原始反馈差异单列。手写断言夹具和共享缓存使用 `tool_check=output`，保留输出检查 |
| `completed_rollouts`、`verified_rollouts`、`successful_rollouts` | 到达终态、实际判分和通过验收的路径数。与原采样一致的零分可完成回放。要求验收时缺少 VERIFY 会报告失败 |
| `timing.by_kind_ns`、`timing.wait_actual_ns` | 各类事件累计耗时与实际等待。终验耗时见 VERIFY，组墙钟见 `elapsed_ns` |
| 报告中每次回放的 `host_resources` | cgroup 峰值内存、GiB·s 积分、完整宿主 CPU 用时和读写字节。缺失量为 null。主机缓存会影响读写量 |

```bash
out="$capture/replay"
sudo -n /usr/bin/python3 "$matrix" --campaign "$capture/frozen/campaign.json" \
  --target "$target" --execute --output "$out"
sudo -n /usr/bin/python3 -m evaluation.rollout.capture_report \
  --capture "$capture" --matrix "$out/matrix.json" --output "$out/report.json"
```

回放退出非零也可生成报告。使用 `--reference` 可单独核对采样时的 A 构建、开关、缓存与配置，并从相邻的私有日志提取反馈差异摘要。常规回放允许改变宿主和后端配置，仍检查镜像、输入和冻结事件。

未冻结的采录可用 `python3 -m evaluation.rollout.capture_report --capture "$capture" --incomplete --output "$new_report"` 核对中断阶段、未决请求和清理结果。

### 分开计量任务和终验

需要把终验开销移出在线轨迹的计时轮时，另开一个目录，以相同的清单、后端和资源参数运行 `--no-verify`。只有唯一配对的终验结果可以用于已验证的性能比较。

```bash
sudo -n /usr/bin/python3 "$matrix" --campaign "$capture/frozen/campaign.json" \
  --target "$target" --no-verify --execute --output "$out-timing"
sudo -n /usr/bin/python3 evaluation/AgentSandboxBench/scripts/export_paper_artifacts.py \
  --results "$out-timing" --verification-results "$out" --output "$out-tables" --audit
```

### 用固定回复复查 HF、C4 与 Xarray

准备好[各项离线资产](../workloads/LIVE_SAMPLING_TODO.md)和对应的 target 后，可用同一个入口在 A 上录制两条固定回复路径，再由两个后端回放。以下命令中的 `task` 也可设为 `reshard-c4-data` 或 `pydata__xarray-6992`。每次使用新目录，原始输出仅保存在本机。

```bash
task=hf-model-inference
fixture=evaluation/.artifacts/fixture-"$task"
sudo -n /usr/bin/python3 evaluation/workloads/tools/record_task_fixture.py \
  --task "$task" --target "$target" --output "$fixture"
sudo -n /usr/bin/python3 "$matrix" --campaign "$fixture/frozen/campaign.json" \
  --target "$target" --execute --output "$fixture/replay"
sudo -n /usr/bin/python3 -m evaluation.rollout.capture_report --capture "$fixture" \
  --matrix "$fixture/replay/matrix.json" --output "$fixture/report.json"
```

固定回复标记为 `fixture`，模型请求数为零。以下均为功能检查。

- HF 在模型复制完成、尚无权重映射的轮末采集快照。两个孩子分别执行服务启动和推理，检查服务进程的模型映射或完整性读取。
- C4 默认在两个独立 VM 内分片、还原并检查完整目录树与逐文件字节，再运行原验收器。录制时追加 `--c4-fork` 可在分片写出后保留快照。主干先原地还原并终验。恢复的分支复查持久 Bash、分片名、大小和 SHA-256，再独立还原与终验。
- Xarray 检查只有锁定基线的 Git 对象，复现负长度异常后保留快照。主干写入标记、终验并回收后，子路径检查工作树仍干净且标记未带入。采录要求两条路径的 pytest 都实际跑出 12 项失败、退出码 1，原验收奖励均为 0。参考回放逐项比较工具反馈并核对终验奖励。

单独检查 C4 持久会话失效时运行以下诊断。两台新 A 依次写出和还原同一形状的小文件树，再人为改变一个文件。全局 `set -e` 使比较失败时会话退出，子 shell 内的 `set -e` 使该次工具返回 1 并保留父会话。两边都检查失败后的写入未执行。诊断不使用历史未决命令，不生成采样组。

```bash
sudo -n /usr/bin/python3 evaluation/workloads/tools/tests/native_c4_session.py \
  --target "$target" --output evaluation/.artifacts/c4-session-01
```
