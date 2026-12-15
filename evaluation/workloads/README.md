# Agent 工作负载

[三任务运行步骤](../README.md)涵盖镜像准备、四路采样、离线编译和双向回放。工作负载和模型客户端在宿主侧管理，只有工具命令在 VM 内执行。

[任务目录](tasks/) 是采样和回放的唯一工作负载清单。各目录提供 `manifest.json`、`prompt.json`、`assets.lock.json`、`validator.json` 及来源记录。历史选型见[工作负载说明](../../docs/evaluation/workloads.md)。[输入缺口表](LIVE_SAMPLING_TODO.md)由清单生成，本阶段实测见[九组配对结果](../../docs/evaluation/results/FAIR-RESULTS.md)。

19 个任务中包含独立的 SQLite 任务。任务库保留 199 条去重的公开轨迹和 21 条历史轨迹，记录原始命令和来源。这两类轨迹均不参与真实模型等待统计。ASB 的兼容适配器可从任务清单和验收器导出 14 项历史配置和三套 Exp3 输入。

## 无密钥使用

[线性轨迹调查](../../docs/evaluation/analysis/trace-opportunities.md)按任务核对动作前缀、分歧位置和文件生成后的使用。执行 `python3 evaluation/workloads/tools/trace_opportunities.py --check` 可只读复查，不执行记录中的命令。

从仓库根目录使用 Python 3.11 或更高版本。下列预检、测试和矩阵规划均不访问模型。

```bash
python3 -m venv evaluation/workloads/.artifacts/venv
source evaluation/workloads/.artifacts/venv/bin/activate
python3 -m pip install -r evaluation/workloads/requirements.txt
python3 evaluation/workloads/tools/task_inputs.py
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task hf-model-inference --campaign-id trial01 --dry-run
python3 -m pytest -q evaluation/workloads/tools/tests
python3 evaluation/workloads/tools/validate_workloads.py --strict --all
python3 evaluation/workloads/tools/export_compat.py --check
python3 evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py \
  --campaign evaluation/workloads/campaigns/offline-smoke/campaign.json \
  --output evaluation/.artifacts/offline-smoke
```

预检会列出缺口。用 `python3 evaluation/workloads/tools/task_inputs.py --task SQLite_494 --fetch` 显式下载锁定文件。默认外部缓存是 `evaluation/workloads/.artifacts/public/`，可以用 `--cache` 指定位置，采样和矩阵使用 `--asset-cache` 指向同一位置。下载阶段固定资产，VM 运行前只检查路径和大小。OCI 镜像另由 AgentENV 镜像准备流程获取。只有构建配方、缺少执行文件或缺少验证依赖时，采样会在读取凭据之前拒绝执行。

- SQLite 在工作副本保留 1024 字节页和 WAL。判分检查两行更新、其余 183976 行、表结构与完整性。
- HF 镜像在 `/opt/asb-input` 提供锁定的 DistilBERT 源文件，目标目录留给模型部署。终验单独装入固定版本的官方测试，执行模型、服务、六句情感分析及 HTTP 错误处理检查。C4 先核对 9,898 个源文件的摘要，再重排各文件的首条记录生成独立输入，解压前移除临时输入，最后检查目录限制和文件哈希。C4 使用公开样本的离线变体，未使用官方隐藏分片。
- 分词任务独立计算 1000 行数据中物理、化学和生物的 26 条记录。Vim 使用上游宏约束及重新生成的输入和预期输出。判分程序在模型停止后运行。
- PDF.js 的本地镜像锁包含离线 npm 源。启动时拒绝已有 `node_modules` 的状态。历史基础镜像的导出信息保留在资产锁中。
- Cython 的本地镜像提供 `pyknotid.git` 和 wheel，扩展编译由模型在工作 VM 执行。

## 如何采样

### 使用实验室 EPCC 号池

1. 用实验室飞书账号登录 [EPCC](https://llm-epcc.com)。旧账号可在个人设置的安全与访问、登录与认证中绑定飞书。
2. 打开「API 密钥」创建密钥，在「模型广场」核对可用模型。当前[正式配置](profiles/v2/epcc.json)指定 `gpt-6.2-sol`、`high` 和非流式 Responses。更换模型要使用新的配置和批次，原始回执保留实际模型字段。
3. 在运行采样器的宿主终端导出 `EPCC_API_KEY`。已在 `~/.bashrc` 设置时，打开新终端或执行 `source ~/.bashrc`。下面的 Bash 命令只在缺失时静默读入，不会将值写进命令历史。

~~~bash
if [[ -z ${EPCC_API_KEY:-} ]]; then
    read -rsp 'EPCC API key: ' EPCC_API_KEY
    printf '\n'
fi
export EPCC_API_KEY
sudo -n --preserve-env=EPCC_API_KEY /usr/bin/python3 -c 'import os; assert os.environ.get("EPCC_API_KEY")'
~~~

[采样器](tools/model_client.py)只读取所选供应商的环境变量，密钥不写入配置、提示、轨迹、VM 或 Git。正式入口调用 sudo 时只显式保留对应密钥变量。避免打印环境、在命令行写明文或开启 `set -x`。遇到 401，检查密钥是否过期、权限是否包含所选模型、当前 shell 是否已导出变量。连接和重试次数见私有请求回执。已暴露的凭据应在号池控制台撤销并换新。

无需安装 Codex 或 Claude Code 即可采样。若要沿用实验室教程单独检查客户端连通性，在用户目录配置对应工具，重启终端后可发一条简短请求。两种客户端的会话均不会录入本实验。

| 客户端 | 接入方式 |
| --- | --- |
| 项目采样器 | `DAG_PROVIDER=epcc`，固定地址 `https://llm-epcc.com/v1/responses`。使用 `store=false`，工具反馈由宿主按轮回传 |
| Codex | 在用户配置 `~/.codex/config.toml` 选择 `model_provider = "epcc"`。在 `[model_providers.epcc]` 指定 `name = "EPCC"`、`base_url = "https://llm-epcc.com/v1"`、`wire_api = "responses"` 和 `env_key = "EPCC_API_KEY"`。自定义目录仅供客户端选择模型 |
| Claude Code | 只在该客户端进程内设置 `ANTHROPIC_BASE_URL=https://llm-epcc.com`、相应的认证环境变量和号池支持的 `ANTHROPIC_MODEL`。客户端安装和登录独立于项目 |

从仓库根目录按[实验指南](../README.md)准备 target 和两套镜像，先做本地预检。确认 `provider`、模型、推理档位和任务后再运行 `sample`，实际调用会产生费用。

~~~bash
export DAG_PROVIDER=epcc DAG_TARGET=evaluation/.artifacts/epcc/target.json
export DAG_BATCH="epcc-$(date +%Y%m%d-%H%M%S)"
export DAG_OUT="evaluation/.artifacts/$DAG_BATCH"
evaluation/run.sh plan xarray grpo
evaluation/run.sh sample xarray grpo
evaluation/run.sh inspect xarray grpo
~~~

GRPO 按顺序启动四个隔离的冷沙箱。后续会话只得到所选历史前缀的命令，必须由模型重新调用工具。TVCache 离线复用同组，BPO 独立条件续采。详见[前缀判定与调度](../rollout/README.md#四路离线前缀共享)。

默认单次 HTTP 600 秒，单条工具 180 秒，模型可见工具反馈 32 KiB。EPCC 不发送回复长度限制，不设置总 token、费用、工具数、轮数或整组时长预算。预检显示的 500000 只用于并发记账预留。接口 usage 与估算费用分列。冻结后回放、检查和汇总均无需密钥。

### 直接调用采样器和其他供应商

四路脚本默认选择 EPCC，实验命令显式设置供应商。通用入口 `live_sample_rollouts.py` 使用 EPCC 时传 `--provider-profile evaluation/workloads/profiles/v2/epcc.json`。下文为通用入口的独立样例。

准备好 upstream 构建、目标镜像和凭据后，用 `--online` 启动真实请求。默认[配置](profiles/v2/deepseek.json)使用宿主环境的 `DEEPSEEK_API_KEY` 和开启思考的 `deepseek-flash`。**默认不设本地回复长度、上下文、累计 token、费用、工具数、轮数或整组时长上限。** 费用按实际请求产生。普通路径由模型自行结束。Beam Search 和 MCTS 仍按策略决定扩展深度。

从仓库根目录选择[一个样例](profiles/v2/pilot.json)。每次只运行一组，并发度由所选策略决定。预检只读本机输入。在线运行需要 VM 权限。

| `--pilot` | 任务和策略 | 观察点 |
| --- | --- | --- |
| `xarray-cold`、`hf-cold` | Xarray 或 HF · `cold-grpo` | 4 台独立冷启动 VM，分别完成原题 |
| `hf-setup` | HF · `setup-prefix` | 权重就绪后拍快照，两条续跑分别启动服务 |
| `c4-cold` | C4 · `cold-grpo` | 两台独立 VM 各自编写并测试分片及还原程序 |
| `xarray-branch` | Xarray · `branch-uniform` | 从完整轮末均匀保留一个快照。主干验收并回收后并发恢复 4 路，共 5 条路径 |
| `hf-beam` | HF · `beam-search` | 深度 3，同层并行扩展 2 个候选，中间层保留 1 个，最后两路自行收尾 |
| `c4-mcts` | C4 · `mcts` | 4 次模拟，扇出 2，深度 2，检查 UCT 选择与回传 |

**树搜索与自然终止。** Beam 和 MCTS 默认启用 `--complete-leaves`。到达搜索深度的未结束叶子在原 VM、原上下文中继续运行，直到模型停止或出现故障。显式 `--no-complete-leaves` 仅用于检查搜索结构。Beam 按可用 VM 数分批并发，在同批候选返回后稳定排序，冻结批次间依赖。MCTS 仍按 UCT 顺序扩展，阶段探测与终验分别记录。

同一组保持题面和推理强度一致。DeepSeek Flash 样例使用 `low`。若模型自然结束仍无法解题，可为下一组指定 `--reasoning-effort high` 并换新批次名，保留前一组的记录。回归任务可选 `--repo-guidance` 提供通用检出和测试提示，四路 Xarray 保留原题面并开启该提示及行为自检。每条工具反馈默认保留 32 KiB，超长时展示头尾与截断标记。该窗口独立于模型回复长度，回放使用轨迹记录的窗口。

以下命令仅做本地预检。

```bash
sampler=evaluation/workloads/tools/live_sample_rollouts.py
python3 "$sampler" --pilot xarray-branch --reasoning-effort high --campaign-id xarray-high-01 --dry-run
python3 "$sampler" --pilot hf-beam --complete-leaves --campaign-id hf-complete-01 --dry-run
python3 "$sampler" --pilot c4-mcts --complete-leaves --campaign-id c4-complete-01 --dry-run
```

**录制一组真实轨迹。**

```bash
target=evaluation/.artifacts/target.json
sampler=evaluation/workloads/tools/live_sample_rollouts.py
sudo -n /usr/bin/python3 -m evaluation.rollout.prepare_images --target "$target" --task reshard-c4-data
python3 "$sampler" --pilot c4-cold --campaign-id trial01 --target "$target" --dry-run
sudo -n --preserve-env=DEEPSEEK_API_KEY /usr/bin/python3 "$sampler" \
  --pilot c4-cold --campaign-id trial01 --target "$target" --online
```

采样始终使用原版 AgentENV（A），默认下层缓冲读、DAMON 开启。`--a-direct-io on` 仅为根盘只读下层启用 O_DIRECT，可写上层保持缓冲。`--a-damon off` 关闭 guest DAMON 回收。也可在 `--target` JSON 中设置 `a_direct_io` 和 `a_damon` 布尔值。新清单记录开关 `sampling_a_settings` 和缓存条件 `sampling_cold`，续采与参考复验沿用同一设置。详见[参数说明](../rollout/README.md#调整-a-的读取与回收策略)。

每条工具命令产生一个 TOOL 事件，模型每轮记录一次 MODEL_WAIT，含无工具的最后一轮。默认 DeepSeek 请求省略 `max_tokens`。按[接口说明](https://api-docs.deepseek.com/zh-cn/api/create-chat-completion/)，服务端对当前低强度思考模式默认提供 64K 输出，关闭思考时为 8K。`completion_reserved_tokens` 是并发记账估值，实际 token 数取响应中的 usage。模型输出和工具反馈分别计量，`max_tool_output_bytes` 只限制返回给模型的命令输出。可用 `--thinking disabled` 单独诊断，改变配置需另取批次名。

如需 OpenAI，使用 `--provider-profile` 指向独立配置。将 `provider` 改为 `openai`，移除 `thinking`，指定正整数 `max_completion_tokens`、模型、返回版本 `response_model`、推理档位与版本化价格，使用 `OPENAI_API_KEY`。各供应商使用独立凭据和固定地址，互不回退。

默认单次 HTTP 请求超时 600 秒，单条工具命令超时 180 秒。默认仅重试明确拒绝的 HTTP 429 和 503。EPCC 配置额外开启 `retry_unanswered`。在没有总 token 和费用限制时，传输异常及 HTTP 500、502、504 可在同一轮发出新请求，最多重试 4 次。所有尝试和退避均保留。未确认响应可能已计费，`unknown_usage_attempts` 单列次数，整批费用估计留空。只对收到并验证的回复执行工具，不重发工具。若启动、恢复或执行时控制器报告 `shell_exited`，采样器停止发起新操作与重试，等待已发请求的回执，再清理 VM 和快照。失败组不封存，不在新 Bash 中续跑。私有 `journal.jsonl` 的 `tool_intent` 记录已检查过的模型命令、摘要、调用 ID 与超时，`tool_indeterminate` 保留摘要和已知会话错误。退出码可帮助定位失败，不能据此判断此前的写入均未生效。核对未决请求、磁盘与回收回执后再决定后续实验。日志不得发布。

显式设置 `--max-cost-usd`、`--max-total-tokens`、`--wall-seconds` 才会限制整批采样，`--max-turns` 和 `--max-tools` 限制每条路径。供应商配置中的 `max_context_tokens` 和 DeepSeek 或 EPCC 的 `max_completion_tokens` 可以指定正整数。启用预算时，按序列化输入字节和输出预留量保守检查并发请求。遇到本地上下文或费用上限，仍对健康 VM 做终态验收。费用按配置价格估算。

提前停止时检查 `MODEL_WAIT.finish_reason`、`admission` 和请求回执。若 DeepSeek 返回 `length`，按有效 usage 结算，整轮工具调用均不执行，仍验收之前已完成的工作。请求结果不明时保留估算预留。未冻结的批次可生成[中断报告](../rollout/README.md#核对真实采样和回放)。原始反馈只写私有日志。

**回归任务。** 在一次性 VM 中检查 `/testbed` 的基线和工作树，仅保留基线对应的 Git 对象，阻止从其他分支、标签或 reflog 读到未来修复。模型停止后，以独立 Git 索引从锁定基线生成官方测试，只把指定测试文件写入工作树，保留模型的源码改动和依赖。测试无法准备时记为验收故障。Xarray 固定 Python 集合迭代种子以便复现输出。

默认 `cold-grpo`、一组一条路径。采样输出位于 `evaluation/.artifacts/sampling/<task>/<campaign>/`。直接用 `frozen/campaign.json` [回放和核对](../rollout/README.md#核对真实采样和回放)。命令可能包含私有内容，请将采录目录留在本机。

## 多路径实验选项

**按组暂停与续采。** 例如首次使用 `--groups 4 --pause-after-groups 2 --online`。也可在运行中的批次目录创建空文件 `PAUSE`，控制器在下一组完成时停止接纳，等剩余活跃组全部结束。看到 `PAUSED` 后移除该文件，沿用同一命令及预算，去掉 `--pause-after-groups 2`，加上 `--resume`。再次分段时指定新的累计组数。所有组完成前不发布可回放的事件清单。

控制器只在 VM、快照和服务清理得到确认后保存组边界。恢复会先核对采样宿主、构建、任务、供应商、配置、预算和日志末尾，从下一组开始，不重发旧请求。宿主限制仅用于续采，封存后的 A 组复验可使用其他主机。时间线分段记录，停机时间不计入模型等待。进程被强制终止、存在未确认的写操作或请求、日志已改变、批次已封存时均拒绝续跑。组内不跨进程恢复。

| 策略 | 参数和计数 |
| --- | --- |
| `cold-grpo` | `--group-size` 个独立 VM 请求，允许重复路径 |
| `setup-prefix` | 任务初态探测、整轮结束后首次满足准备条件才拍照，释放父 VM 后独立续采。无合格切点单列 |
| `bpo` | `--branch-turn 2 --group-size 4` 在第二轮末保存主干，主干结束后并发恢复三条路径。可用 `--dag-guide` 记录统一的开场要求 |
| `branch-uniform` | `--seed` 控制蓄水池抽样，保留至多 `--branch-points` 个完整边界。每处 `--fanout` 包含主干，主干回收后再恢复子路径。单切点、扇出 2 时只有一个子 VM，扇出 3 才能同时运行两个子 VM |
| `beam-search` | 每轮真实执行候选并按任务阶段探测排序，保留 `--width` 个候选，同分按分支 ID 裁决 |
| `mcts` | 按 UCT 选择、独立单轮扩展、阶段评分或终态判分和访问次数回传。使用 `--simulations` 和 `--depth` 限制搜索 |

同组并发、批次数和同时活跃组数分别设置。阶段评分和 setup 探测由任务预先登记。阶段二值分只指导候选选择。只有通过独立终态验收才计任务成功。

离线 TVCache 用原始 GRPO 轨迹和 [DAG 编译器](../rollout/offline_prefix.py)。使用旧版在线 TVCache 前，在 `cold-grpo` 采样时以 `--cache-policy PATH` 冻结一份 JSON，例如 `{"deterministic":true,"allowed_commands":["pwd"]}`。只列入已确认在任务初态和相同历史下能确定性复现的命令。命令按原始字节匹配。第一次执行未登记命令后，该分支后续操作均在私有 VM 内执行。

## 归档维护

公开轨迹导入依次调用 `tools/fetch_public_trajectories.py --all` 和 `tools/build_topologies.py --all`。来源固定在 [sources.lock.json](sources.lock.json)。`validate_workloads.py --verify-raw` 要求本机完整来源缓存。原始试跑、模型权重和数据库不入库。旧格式、模型替身和容器回归测试仅用于解释历史输入，正式入口不启动容器，也不根据历史公共前缀推断新策略。
