# Agent 工作负载

[任务目录](tasks/) 是采样和回放的唯一工作负载清单。各目录提供 `manifest.json`、`prompt.json`、`assets.lock.json`、`validator.json` 及来源记录。选型和实验口径见[工作负载说明](../../docs/evaluation/workloads.md)。[输入缺口表](LIVE_SAMPLING_TODO.md)列出各任务尚缺的镜像与依赖。

19 个任务包含 199 条去重的公开轨迹、21 条历史轨迹，另有 SQLite 独立任务。两种历史输入保留原始命令和来源，不参与真实模型等待统计。ASB 的历史适配器从任务清单和验收器投影，仍能导出 14 项历史配置和三套 Exp3 输入。

## 无密钥使用

从仓库根目录使用 Python 3.11 或更高版本。下列预检、测试和矩阵规划均不访问模型。

```bash
python3 -m venv evaluation/workloads/.artifacts/venv
source evaluation/workloads/.artifacts/venv/bin/activate
python3 -m pip install -r evaluation/workloads/requirements.txt
python3 evaluation/workloads/tools/task_inputs.py
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task hf-model-inference --campaign-id trial01 --strategy setup-prefix --dry-run
python3 -m pytest -q evaluation/workloads/tools/tests
python3 evaluation/workloads/tools/validate_workloads.py --strict --all
python3 evaluation/workloads/tools/export_compat.py --check
python3 evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py \
  --campaign evaluation/workloads/campaigns/offline-smoke/campaign.json \
  --output evaluation/.artifacts/offline-smoke
```

预检会列出缺口。用 `python3 evaluation/workloads/tools/task_inputs.py --task SQLite_494 --fetch` 显式下载锁定文件。默认外部缓存是 `evaluation/workloads/.artifacts/public/`，可以用 `--cache` 指定位置，采样和矩阵使用 `--asset-cache` 指向同一位置。下载阶段固定资产，VM 运行前只检查路径和大小。OCI 镜像另由 AgentENV 镜像准备流程获取。只有构建配方、缺少执行文件或缺少验证依赖时，采样会在读取凭据之前拒绝执行。

- SQLite 在工作副本保留 1024 字节页和 WAL。判分检查两行更新、其余 183976 行、表结构与完整性。
- HF 使用官方题面路径和固定 DistilBERT 资产，按独立推理结果对照接口。C4 检查原样本的文件树、分片限制和完整字节。两者都是本地功能验收。
- 分词任务独立计算 1000 行数据中物理、化学和生物的 26 条记录。Vim 使用上游宏约束及重新生成的输入和预期输出。判分程序在模型停止后运行。
- PDF.js 的本地镜像锁包含离线 npm 源。启动时拒绝已有 `node_modules` 的状态。历史基础镜像的导出信息保留在资产锁中。
- Cython 的本地镜像提供 `pyknotid.git` 和 wheel，扩展编译由模型在工作 VM 执行。

## 在线采样

仅在提供凭据并准备好 upstream 构建和目标镜像后使用 `--online`。默认 [DeepSeek 配置](profiles/v2/deepseek.json) 从宿主环境读取 `DEEPSEEK_API_KEY`。可用 `--provider-profile` 指定独立 OpenAI 配置，将 `provider` 改为 `openai`，移除 `thinking`，指定模型、返回版本 `response_model`、推理档位和版本化价格，使用 `OPENAI_API_KEY`。两者的 API 地址固定，禁止跨厂商回退。

```bash
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task reshard-c4-data --campaign-id trial01 --backend agentenv-upstream \
  --strategy cold-grpo --group-size 8 --max-live-vms 4 --max-inflight-requests 4 \
  --max-total-tokens 100000 --max-cost-usd 2 --online
```

采样始终使用原版 AgentENV（A），默认下层缓冲读、DAMON 开启。`--a-direct-io on` 仅为根盘只读下层启用 O_DIRECT，可写上层保持缓冲。`--a-damon off` 关闭 guest DAMON 回收。也可在 `--target` JSON 中设置 `a_direct_io` 和 `a_damon` 布尔值。新清单记录开关 `sampling_a_settings` 和缓存条件 `sampling_cold`，续采与参考复验沿用同一设置。详见[参数说明](../rollout/README.md#调整-a-的读取与回收策略)。

一条命令只对应事件流中的一次工具调用。模型每轮等待一次，零工具终止轮也被记录。预算在并发请求发出前按序列化输入字节与输出上限保守预留，收到用量后结算。费用为配置估算值。只重试明确拒绝的 HTTP 429 和 503。请求状态不明时停止接纳，保留私有操作日志。

`--max-cost-usd` 和 `--max-total-tokens` 是单个 campaign 的上限。多批次运行前按总预算拆分，未确认的请求保留预留额。上下文上限也按序列化字节保守估算，可能早于服务端限制停止生成。遇到上下文或费用上限，仍对健康 VM 做终态验收。供应商状态不明或工具超时的路径单列。

**可选的输出建议。** `--output-guidance reproducible-v1` 在系统提示中建议模型按名称排序、精简目录输出、避免打印 PID 和进度条，并在有界重试后报告功能检查结果。任务题面、实际命令和反馈保持原样。默认不追加建议。启用后会记录版本，系统提示和采样策略的摘要随之改变，续采必须沿用同一设置。可与 `--feedback-policy shell-v1` 一起使用，两项独立生效。

**回放规则在采样前确定。** 默认 `--feedback-policy strict`。可显式选择 `shell-v1`，只对完整的长格式目录行时间、带明确标记的服务 PID 和 pytest 汇总用时建立第二档比较。截断时仅接受可见的完整目录行和等宽时间。文件名、大小、测试计数、状态码、信号和超时都参与比较。模型继续收到原始限长反馈。原始摘要随事件冻结，回放没有切换规则的参数。操作日志包含原始限长工具反馈，需和本地会话一起私密保存。

**回归任务。** 在一次性 VM 中检查 `/testbed` 的基线和工作树，仅保留基线对应的 Git 对象，阻止从其他分支、标签或 reflog 读到未来修复。模型停止后，以独立 Git 索引从锁定基线生成官方测试，只把指定测试文件写入工作树，保留模型的源码改动和依赖。测试无法准备时记为验收故障。Xarray 固定 Python 集合迭代种子以便复现输出。

新 A 实例复验与本地汇总见[采样与回放的核对方法](../rollout/README.md#核对真实采样和回放)。

**按组暂停与续采。** 例如首次使用 `--groups 4 --pause-after-groups 2 --online`。也可在运行中的批次目录创建空文件 `PAUSE`，控制器在下一组完成时停止接纳，等剩余活跃组全部结束。看到 `PAUSED` 后移除该文件，沿用同一命令及预算，去掉 `--pause-after-groups 2`，加上 `--resume`。再次分段时指定新的累计组数。所有组完成前不发布可回放的事件清单。

控制器只在 VM、快照和服务清理得到确认后保存组边界。恢复会先核对采样宿主、构建、任务、供应商、配置、预算和日志末尾，从下一组开始，不重发旧请求。宿主限制仅用于续采，封存后的 A 组复验可使用其他主机。时间线分段记录，停机时间不计入模型等待。进程被强制终止、存在未确认的写操作或请求、日志已改变、批次已封存时均拒绝续跑。组内不跨进程恢复。

| 策略 | 参数和计数 |
| --- | --- |
| `cold-grpo` | `--group-size` 个独立 VM 请求，允许重复路径 |
| `setup-prefix` | 任务初态探测、整轮结束后首次满足准备条件才拍照，释放父 VM 后独立续采。无合格切点单列 |
| `branch-uniform` | `--seed` 控制蓄水池抽样，保留至多 `--branch-points` 个完整边界。每处 `--fanout` 包含主干 |
| `beam-search` | 每轮真实执行候选并按任务阶段探测排序，保留 `--width` 个候选，同分按分支 ID 裁决 |
| `mcts` | 按 UCT 选择、独立单轮扩展、阶段评分或终态判分和访问次数回传。使用 `--simulations` 和 `--depth` 限制搜索 |

同组并发、批次数和同时活跃组数分别设置。阶段评分和 setup 探测由任务预先登记。阶段二值分只指导候选选择。只有通过独立终态验收才计任务成功。

使用 TVCache 前，在 `cold-grpo` 采样时以 `--cache-policy PATH` 冻结一份 JSON，例如 `{"deterministic":true,"allowed_commands":["pwd"]}`。只列入已确认在任务初态和相同历史下能确定性复现的命令。命令按原始字节匹配。第一次执行未登记命令后，该分支后续操作均在私有 VM 内执行。

采样输出位于 `evaluation/.artifacts/sampling/<task>/<campaign>/`。不要提交该目录。私有日志不进入 `frozen/`。审查命令和凭据后，用 ASB 的 `--campaign .../frozen/campaign.json --reference --execute` 在全新 A 组上复验。使用同一清单移除 `--reference` 后，矩阵默认比较 A 和完整 IDAX（C）。真实回放分别执行 `--verify` 终验和轻量计时。

## 归档维护

公开轨迹导入依次调用 `tools/fetch_public_trajectories.py --all` 和 `tools/build_topologies.py --all`。来源固定在 [sources.lock.json](sources.lock.json)。`validate_workloads.py --verify-raw` 要求本机完整来源缓存。原始试跑、模型权重和数据库不入库。旧格式、模型替身和容器回归测试仅用于解释历史输入，正式入口不启动容器，也不根据历史公共前缀推断新策略。
