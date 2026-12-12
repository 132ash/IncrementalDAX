# 用同一份冻结轨迹比较 AgentENV 和 IDAX

默认运行 A、C 两个后端。真实采样与参考复验只使用 A。B 仅替换 guest 内核，暂缓测试。参见[设计与评测范围](../../IDAX_sandbox/improvements/evaluation_setup/evaluation_setup_plan.md)和[历史实测](../../IDAX_sandbox/improvements/evaluation_setup/report.md)。

## 入口与目录

从仓库根执行下列命令，追加 `--help` 查看参数。回放与诊断都不调用模型。

| 用途 | 入口 |
| --- | --- |
| 规划、参考复验、批量回放 | [run_evaluation_matrix.py](../AgentSandboxBench/scripts/run_evaluation_matrix.py) |
| 对比采样和回放，定位首个偏离 | `python3 -m evaluation.rollout.capture_report` |
| 检查快照、隔离、恢复与取消 | `python3 -m evaluation.rollout.snapshot_acceptance` |
| 测量持久 Bash、代理及观测开销 | `python3 -m evaluation.rollout.overhead` |
| 审计回执、导出配对结果 | [export_paper_artifacts.py](../AgentSandboxBench/scripts/export_paper_artifacts.py) |

- [backends.py](backends.py) 定义 A/B/C 和开关。[matrix.py](matrix.py) 构造运行计划，[comparison.py](comparison.py) 配对结果。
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

| 后端 | 构建 | 用途 |
| --- | --- | --- |
| A · `agentenv-upstream` | `upstream` | 原版 AgentENV、OverlayBD 和配套内核、VMM、tools |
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

需要其他工作盘时，可在 target 中同时指定 `runtime_root` 和 `image_cache_root` 两个绝对路径。它们必须位于同一挂载点，供镜像缓存使用硬链接。服务进程会降低权限，父目录要允许项目所属组逐级穿过。可用该组所有、权限为 `0710` 的专用父目录。采样与参考复验使用同一份 target。输出可独立存放，输出盘与运行盘均检查余量。跨盘结果单独列出。

夹具需要含 Bash 和 Python 的固定 Xarray OCI 镜像，默认读取 `localhost:15000/idax/xarray-6992`。已有同一镜像的镜像站可在 target 的 `images.offline-smoke` 中指定 `source_digest` 和带 manifest digest 的 `reference`。镜像缺失时先准备对应的本地资产。运行期使用 AgentENV 的网络策略关闭任务对外访问。请勿将密钥放入 target。

下例假定已有本地镜像和 registry 配置。采用暖态，避免在共享宿主上执行全局缓存清理。冷态实验需在独占主机显式打开 `drop_host_caches` 并检查运行前的 backing 驻留。配置和输出目录必须在服务进程可遍历的路径中。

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
- 默认一轮按 A→C 执行，`--rounds 2` 增加 C→A 反向轮。`--backends agentenv-upstream` 或 `--backends idax-full` 可指定单个后端。`--memory-cap-gib` 限制被测 cgroup 内存并关闭其 swap。
- `--monitor-profile off` 关闭可选采集，`light` 为主测量，`calibrated` 增加阶段 PFN 校准，`audit` 额外收集可用的页链证据。重型验证用 `--verify` 或单独复验。校准与性能分开统计。
- 仅确定性独立组可用 `--tvcache`。冻结前声明 `cache_policy.deterministic=true`，按需要设 `min_replay_ns` 及 `max_outputs`。缓存以组和完整调用历史隔离，轮末保存状态，部分命中时从最近的轮末快照重做缺失工具。缓存命中同样检查观测。
- `--resume` 会核对稳定输入和清理凭据。使用 `--retry-failed` 重试已清理的失败尝试，原记录继续保留。遇到未确认的写操作或请求须先检查私有记录。

## 调整 A 的读取与回收策略

以下两项仅控制 A。可在采样、夹具录制和矩阵命令中指定。配置按命令行、target 的 `backends.agentenv-upstream`、target 顶层、默认值的顺序取值。JSON 必须使用布尔值。只运行 C 时请省略这两个命令行选项。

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

C 使用正文直接 I/O 和 Writeback，核对持久 FLUSH，关闭 DAMON。集成 tools 对两个 virtio 盘设置 128 KiB 预读，并设置 `vm.percpu_pagelist_high_fraction=128`。实测值见 `guest_capabilities`。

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

`paired.csv` 仅比较 A→C 的整体系统差异。共同输入、A 的两个开关、重复编号、等待、资源、冷暖、观测和验证条件须匹配。保留排除原因，未观测量留空，夹具数据从正式图中排除。

## 核对真实采样和回放

采样结束后，在全新 A 实例按原始等待复验并运行验收器。`--reference` 必须沿用采样时的构建、配置、冷暖状态和两个 A 开关。新清单分别用 `sampling_cold` 和 `sampling_a_settings` 记录缓存条件与开关。下例假设开关已写入 target。若采样时从命令行覆盖，复验也需传入相同参数。无需模型密钥。

```bash
capture="evaluation/.artifacts/sampling/$task/$campaign_id"
ref="evaluation/.artifacts/reference/$campaign_id"
sudo -n /usr/bin/python3 evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py \
  --campaign "$capture/frozen/campaign.json" --target "$target" \
  --reference --execute --output "$ref"
sudo -n /usr/bin/python3 -m evaluation.rollout.capture_report \
  --capture "$capture" --matrix "$ref/matrix.json" --output "$ref/report.json"
```

回放退出非零也要保留首次尝试并汇总。可多次指定 `--matrix`，附上 A/C 核对结果。报告给出请求、等待组成、并发曲线、重复路径、未判分数与首个偏离。每条路径分别计算 `strict_reproduced` 和按冻结规则的 `reproduced`。两者都要求真实终验。父快照之前的差异影响其派生路径，分叉后的差异不污染独立兄弟。累计事件时间可能包含并行区间，不等于墙钟。

### 分开计量任务和终验

参考组完整复现后，保留相同的 campaign、挂载点、后端集合、等待、资源、重复编号和观测配置。若另测 A 的开关组合，使用新目录，终验与轻量轮传入相同的开关。参考轮单独保存，避免重复引入 A。

```bash
campaign="$capture/frozen/campaign.json"
root=evaluation/.artifacts/example
for phase in verified light; do
  args=()
  if [[ "$phase" == verified ]]; then args+=(--verify); fi
  sudo -n /usr/bin/python3 "$matrix" --execute --campaign "$campaign" --target "$target" \
    --monitor-profile light --output "$root/$phase" "${args[@]}"
done
python3 evaluation/AgentSandboxBench/scripts/export_paper_artifacts.py --audit \
  --results "$root/light" --verification-results "$root/verified" --output "$root/tables"
sudo -n /usr/bin/python3 "$matrix" --execute --campaign "$campaign" --target "$target" \
  --monitor-profile calibrated --verify --output "$root/calibrated"
```

在真实组的 `measurements.csv` 里，`verification_source=inline` 表示本轮已判分，`separate` 表示通过 `verification_run_id` 关联到唯一匹配的终验轮。纯计时轮仍保留 0 次本轮终验，任务成功数留空。缺失或有歧义时标为 `missing`，保留尝试，排除性能比较。输出中的 `verify` 区分是否执行了终验。按 `verify=false` 的轻量轮读纯任务数据，避免将 C4 验收器额外执行的全量分片和还原算到模型操作中。两轮独立运行，不能用写入量相减推断精确的验收写入量。物理页数据另按分支、事件、阶段及存活 VM 数配对。

### 用固定回复复查 HF 与 C4

准备好[各项离线资产](../workloads/LIVE_SAMPLING_TODO.md)和对应的 target 后，可用同一个入口在 A 上生成两条固定回复路径。以下命令中的 `task` 也可设为 `reshard-c4-data`。原始输出仅保存在本机。

```bash
task=hf-model-inference
fixture=evaluation/.artifacts/fixture-"$task"
sudo -n /usr/bin/python3 evaluation/workloads/tools/record_task_fixture.py \
  --task "$task" --target "$target" --output "$fixture"
sudo -n /usr/bin/python3 "$matrix" --campaign "$fixture/frozen/campaign.json" \
  --target "$target" --execute --output "$fixture/matrix"
```

HF 在模型复制完成、尚无权重映射的轮末采集快照。两个孩子分别执行服务启动和推理，检查服务进程的模型映射。C4 分别在两个独立 VM 内执行分片、还原和逐文件比对，再运行原验收器。固定回复标记为 `fixture`，仅用于验证执行和观测链路。
