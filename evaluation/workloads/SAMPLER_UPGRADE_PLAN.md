> 本文件为 v1 历史方案。现行采样和回放入口见 [工作负载说明](README.md)。

# `evaluation/workloads/` 同策略真实在线采样器升级计划（Codex 执行规范）

> **定位**：本计划书用于将 `evaluation/workloads/` 从第一阶段的「跨模型公开轨迹库聚合（`public_multi`）」升级为第二阶段的「**任务无关、基于 DeepSeek API 的同策略容器内真实在线采样（`live_llm`）**」，使论文 Evaluation 的所有 Rollout 拓扑（Cold-Start GRPO、Setup-Prefix GRPO、TVCache LPM Trie、BPO / Tree-GRPO、MCTS / Beam Search）均具备真实 RL 训练策略分布、100% 容器可执行性、精确 Token / Think-Time 指标与可验证的运行时落盘凭据。
>
> **范围约束（重要）**：**最终论文选用的 Workload 集合尚未敲定，本升级计划严禁写死任何目标任务清单或领域特定逻辑。** 采样器必须完全**任务无关（Task-Agnostic）**——任何符合 `manifest.json` + 任务 Prompt + 固定 OCI 镜像接口的任务（无论来自现有 18 个候选目录，还是后续新增任务），都应能以同一套命令完成采样、建树、验收与回放导出。

---

## 1. 为什么必须升级采样器

现有 `public_multi`（18 项任务、199 条公开轨迹）已经验证了统一 schema、离线门禁和兼容导出管道，但作为 RL Rollout 系统评测的真实输入，存在四个结构性缺陷：

| 维度 | 现状（跨模型 `public_multi`） | 真实 RL Rollout 需求（如 TVCache / GRPO / BPO） | 本次升级解法（`live_llm`） |
| --- | --- | --- | --- |
| **策略同源性与推理质量** | 单任务混杂 6–12 个不同厂商模型与框架，前缀复用率仅 `0.00%–4.92%`，部分任务通过率 `0/14` | 单一固定策略模型 + 固定 Prompt + 强推理能力（带 Thinking CoT），同策略前缀复用自然在 `15%–40%+` | 固定单一 DeepSeek API 策略（主力 `deepseek-flash` + `thinking: enabled`，高难可选 `deepseek-v4-pro`）+ 唯一 `bash` 工具 |
| **可执行性与验证** | 混杂 `read_file`/`tool_call`/`terminal_input` 等非标工具，存在大量执行失败轨迹 | 每步命令必须在锁定 OCI 镜像中**真实执行并记录精确 `cwd` 与退出码**，否则无法复现真实 I/O 热点 | 每条轨迹在隔离 Docker 容器内实时执行，冻结真实 `command` / `cwd` / `expected_exit_code` |
| **Setup 与 Checkpoint 凭据** | 缺少运行期热点落盘 receipt，导致 `grpo_setup.json` 无法生成，`mcts_chain` 全部 `is_checkpoint=false` | 需要可验证的磁盘状态凭据（`setup_receipt.json`）与真实容器文件系统快照（Checkpoint） | 采样器在真实容器内校验 `incremental_layer_profile` 并落盘 receipt；分叉模式通过真实容器快照续采 |
| **Think-Time 与分叉真实性** | 部分公开库缺失精确 `output_tokens`；历史 `exp3` 手工给分支注入不同子目标（易受审稿人质疑） | 需要精确 `usage.completion_tokens`、`reasoning_tokens` 与真实 API 延迟；分叉必须来自**不改 Prompt 的自然采样** | 强制记录 `token_source="exact"` + 独立时延/思考 sidecar；分叉续采**禁止修改 System Prompt 或注入假分支指令** |

---

## 2. 硬性设计红线（Non-Negotiables）

Codex 在设计与实现过程中必须严格遵守以下红线：

1. **严禁写死目标 Workload**：不得在采样器代码中硬编码任务 ID、仓库路径、语言特定构建命令或固定任务子集。所有任务差异必须通过任务目录配置（`manifest.json`、`validator.json`、任务 Prompt 来源）与 CLI/Profile 参数驱动。
2. **严禁篡改 Prompt 制造假分叉**：在分叉续采（`continuation`）和树搜索（`beam_mcts`）模式中，子分支必须继承父节点**逐字节一致的 System Prompt 与历史 `messages`**（含多轮 tool-call 内的 `reasoning_content`），严禁像旧版 `moti/experiments/exp3-RL-fork` 那样给不同分支注入人工编写的子目标提示。分支多样性仅来自模型自身采样随机性与真实容器反馈。
3. **严禁污染既有 Split**：现有 `public_multi`（199 条）与 `legacy_exp3`（21 条）轨迹、拓扑（`topologies/*.json`）以及 `moti/`、`idaxfs/`、`baselines/`、`AgentSandboxBench/` 均保持原样，**零破坏**。`live_llm` 轨迹与其生成的拓扑必须按 `campaign_id` 独立存放，严禁将跨模型 `public_multi` 与同策略 `live_llm` 混入同一棵前缀树。
4. **严禁泄露凭据与超限大文件**：DeepSeek API Key 仅从本地 Git 忽略的密钥文件（遵循仓库 `.gitignore` 规则 `**/deepseekAPI`，如 `evaluation/workloads/deepseekAPI` 或 `moti/deepseekAPI`）或环境变量 `DEEPSEEK_API_KEY` 读取，**绝不可**写入 `provenance.json`、JSONL、日志或 sidecar，且读取密钥文件前必须校验其未被 `git` 追踪。完整原始 LLM transcript 与容器 stdout/stderr 归档在 `.artifacts/live_sampling/`（不入 Git），入库规范化文件必须严格 `< 950 KiB`。
5. **离线可测试、断点可续采、费用可控**：整个采样器必须支持 `--dry-run` 与 Mock DeepSeek Client / Mock Container 离线单元测试（无需联网、无需 API Key、无需拉取大镜像即可验证全部核心逻辑）；真实采集中遇到 API 限流、超时或费用上限时支持按 `(campaign_id, rollout_id)` 幂等断点续传，并通过 `--max-total-tokens` / `--max-cost-usd` 与严格工具输出截断控制成本。

---

## 3. 核心架构：任务无关的「配置 × 驱动 × 采样模式」解耦设计

将采样器拆分为高内聚、零任务硬编码的模块，全部位于 `evaluation/workloads/tools/` 下：

```text
evaluation/workloads/
├── profiles/                              # 可复用的 DeepSeek 采样策略模板（与具体任务解耦）
│   ├── tvcache_indep_k8.json              # Mode A：同策略独立采样（默认 deepseek-flash + thinking: enabled, effort=low）
│   ├── tvcache_indep_k8_notk_temp.json    # Mode A 可选对照：thinking: disabled + 混合温度（0.7 / 0.3）
│   ├── bpo_continue_k8.json               # Mode B：不改 Prompt 的检查点续采（默认 deepseek-flash + thinking: enabled, effort=low）
│   └── mcts_beam_d3_b2_k2.json            # Mode C：扩展-校验-剪枝-回溯树搜索（默认 deepseek-flash + thinking: enabled, effort=low）
├── schema/
│   ├── manifest.schema.json               # 兼容保留（仅增量可选字段）
│   ├── provenance.schema.json             # 补全 live_llm_sample 严谨字段约束
│   ├── trajectory_step.schema.json        # 保持 v1.0 严格向后兼容
│   ├── topology.schema.json               # 扩展支持 live_llm 树节点 verifier/checkpoint 元数据
│   ├── sampling_profile.schema.json       # [新增] 采样策略 Profile Schema（含 thinking / reasoning_effort / 预算配置）
│   └── timing_sidecar.schema.json         # [新增] 逐步骤真实 Think-Time、Cache Hit 与费用 Sidecar Schema
└── tools/
    ├── deepseek_client.py                 # [新增] DeepSeek API 客户端（deepseek-flash / deepseek-v4-pro、Thinking + Tool Calls、峰谷计费与预算护栏）
    ├── container_driver.py                # [新增] 隔离 Docker 容器执行、快照（commit/tag）、清理与热路径 Receipt 采集器
    ├── live_sample_rollouts.py            # [新增] 统一采样主入口（支持 Mode A / B / C、本地 key 自动发现与断点续采）
    ├── build_topologies.py                # [升级] 保持 public_multi 不变，新增按 campaign_id 构建 topologies/live/<campaign_id>/
    ├── validate_workloads.py              # [升级] 新增 live_llm 严格门禁（防伪造、防串 Prompt、防密钥泄露、校验 Receipt）
    └── tests/
        └── test_live_sampler.py           # [新增] 全离线 Mock DeepSeek + Mock Container 端到端测试
```

### 3.1 任务无关的输入契约（Task Contract）

采样器启动时，对任意 `--task <task_id>`（或未来尚未登记的新目录 `--task-dir <path>`）仅读取以下通用接口：

1. **运行环境（Image & Resources）**：
   - 默认读取 `tasks/<task_id>/manifest.json` 的 `image.reference` / `image.digest` 与 `resources`；
   - 支持 `--image <local_or_pinned_oci_ref>` 覆盖（用于尚未发布 OCI digest、仅锁定 `dockerfile` / `build_recipe` 的任务在本地构建后传入），并自动通过 `docker image inspect` 抓取真实不可变 `RepoDigests` / Image ID (`sha256:...`) 写入 `provenance.json`。
2. **任务指令（Task Prompt）**：
   - 按固定优先级解析：`--prompt-file <path>` > `tasks/<task_id>/prompt.md` > `tasks/<task_id>/compat/` 或已锁定元数据中的原始问题陈述；
   - 若任务尚未配置 `prompt.md`，采样器应明确报错并提示提供 `--prompt-file`，**绝不自动编造通用 Prompt**；
   - 完整计算 `system_prompt_sha256`、`task_prompt_sha256`、`tool_schema_sha256` 并锁定到 `provenance.json`。
3. **验证器（Optional Verifier）**：
   - 读取 `tasks/<task_id>/validator.json` 或 `--verifier-cmd <shell_cmd>`（返回退出码或浮点分数 `0.0–1.0`）；
   - Mode A / B 在每条轨迹结束后可选执行一次终态验收记录 `verifier_passed` / `verifier_score`；Mode C（`beam_mcts`）在每个候选分支节点执行验收用于 Beam 保留与剪枝决策。
4. **热点路径清单（Optional Hot Paths）**：
   - 读取 `manifest.json` 中的 `incremental_layer_profile`（或 `--hot-paths`），用于在 checkpoint 处自动探测容器内文件是否存在及真实字节数，生成符合 `validate_workloads.py` 规范的逐路径 `setup_receipt.json`。

### 3.2 统一 Agent 执行闭环（Container + Pure Bash Tool）

为了保证采样轨迹与下游 MicroVM / IncrementalDAX 回放 100% 语义一致：

- **唯一工具契约**：仅向模型暴露单一 `bash` 工具（参数 `command: str`），以及可选的显式结束信号（或 `finish` 无副作用工具）。不引入依赖宿主环境的非标编辑器插件，保证归一化后的 `trajectory_step` 100% 为 `tool: "bash"`。
- **持久会话语义与输出截断**：容器内通过有状态 shell 会话（或精确跟踪 `pwd` 与环境变量）执行每条命令，记录执行前精确 `cwd`、命令原文（不做 regex 清洗）、真实 `expected_exit_code`、截断前的 stdout/stderr 字节数与哈希；**回传给模型的观测输出严格截断**（默认 `--max-tool-output-bytes 4096`，保留头尾摘要），防止海量编译日志撑爆上下文并推高后续多轮 Token 费用。
- **默认网络隔离**：任务容器默认以 `--network none` 启动，防止模型联网拉取不可复现外部依赖；仅在显式开启 `--allow-container-network`（并在 `provenance.json` 中标记 `network_isolated: false`）或挂载只读离线资产缓存 `--asset-mount` 时放行。
- **确定性资源与超时护栏**：每个容器绑定 `--memory`、`--cpus`、单步超时（默认 `180s`）、最大步数上限（`max_steps`，默认 `40`）、容器自动清理（`try/finally` + label `idax.live_sampler.campaign=<id>`），防止僵尸容器与磁盘泄漏。

### 3.3 DeepSeek API 模型策略、Thinking 协议与成本/密钥管理

在线采样统一走 **DeepSeek 官方 API**（端点默认 `https://api.deepseek.com/v1`，不部署本地 vLLM）。`deepseek_client.py` 需完整实现以下规范：

1. **推荐模型分层策略（全部由 Profile / CLI 参数配置，绝不硬编码）**：
   - **默认主力策略**：`deepseek-flash` + `thinking: enabled` + `reasoning_effort="low"`（复杂任务可按需升至 `"high"`）——兼具真实思考推理能力、原生 Tool Calls 与极低成本；
   - **高难任务 / 旗舰选项**：`deepseek-v4-pro` + `thinking: enabled`（`reasoning_effort="low"` 或 `"high"`）——用于高难度 SWE / 编译器 / 复杂构建任务或高质量策略对照；
   - **显式控温对照选项**：将 `thinking` 设为 `"disabled"` 时启用 `temperature` 调度（如 `0.7` vs `0.3`），用于显式温度敏感度对比；同时透传支持任意合法模型名，不做写死枚举拒绝。
2. **Thinking Mode + 多轮 Tool Calls 协议适配**：
   - 请求通过 `extra_body={"thinking": {"type": "enabled" | "disabled"}}` 显式控制思考模式；开启时附带 `reasoning_effort`（`"low"` | `"high"` | `"max"`），并**自动剔除 Thinking 模式下 API 不支持的参数**（`temperature`、`presence_penalty`、`frequency_penalty`）；
   - **多轮 `reasoning_content` 回传规范**：开启 Thinking Mode 且处于多轮 tool-call 循环内时，必须将每轮 assistant 响应中的 `reasoning_content` 原样保留在 `messages` 中回传给 DeepSeek API，避免多轮工具调用报错或推理断链；同时将响应中的 `system_fingerprint`（若存在）与实际模型版本锁定至 `provenance.json`。
3. **本地 API Key 安全发现机制**（直接兼容根目录 `.gitignore` 的 `**/deepseekAPI` 规则）：
   - 读取优先级：`--api-key-file <path>` → 环境变量 `DEEPSEEK_API_KEY` → 自动探测 `evaluation/workloads/deepseekAPI` → `<repo>/deepseekAPI` → `moti/deepseekAPI`；
   - 读取任何密钥文件前，先通过 `git ls-files --error-unmatch` 确认该文件**未被 Git 追踪**（若被追踪则直接报错退出，防止误提交泄露）；所有日志、异常栈与 `.raw.json` 归档强制脱敏 `Authorization` Header。
4. **Context Caching 统计、峰谷计费与预算护栏**：
   - 准确采集 DeepSeek API 返回的 `usage.prompt_cache_hit_tokens`、`usage.prompt_cache_miss_tokens`、`usage.completion_tokens` 以及 `usage.completion_tokens_details.reasoning_tokens`；
   - 内置 DeepSeek 峰谷单价表（高峰：周一至周五 UTC `01:00–04:00` 与 `06:00–10:00`，其余时间及周末为非高峰 50% 费率；提供可选 `--off-peak-only` 开关在高峰时段自动等待或提示），每条 rollout 实时输出缓存命中率与估算费用，汇总写入 `.artifacts/live_sampling/<task_id>/<campaign_id>/cost_summary.json`；
   - 内置**并发限流 + 指数退避重试**（处理 HTTP 429 / 5xx / 网络抖动 / 单次请求超时）以及**预算软上限**（`--max-total-tokens`、`--max-cost-usd`）：触达上限时平滑落盘已完成轨迹并停止派生新 rollout，后续可直接 `--resume` 断点续采。

---

## 4. 三种真实同策略采样模式规范

参考 TVCache 与主流 Reasoning-Agent RL（GRPO / BPO / Tree-GRPO / MCTS）的训练范式，采样器统一实现三种可组合模式，通过 `--mode` 选择：

### 模式 A：`independent` — 同策略独立采样（Cold-Start GRPO & Online TVCache）

- **适用场景**：模拟真实 RL 训练批次中，**同一策略模型**从 Step 0 独立探索同一任务 $K$ 次（例如 $K=8$ 或 $K=16$），用于构建 **Cold-Start GRPO** 与 **Online TVCache LPM Trie**。
- **执行流程**：
  1. 固定 `model_name`、`thinking`、`reasoning_effort`、`system_prompt`、`task_prompt` 与初始锁定容器镜像。
  2. 为每条 rollout 分配独立 `rollout_index`：
     - 当 `thinking="enabled"`（默认主力配置）时，依靠推理模型原生采样随机性并行探索 $K$ 路（可按 Profile 配置统一 `reasoning_effort="low"` 或分档组合）；
     - 当 `thinking="disabled"`（控温对照配置）时，按 Profile 的 `temperature_schedule` 分配温度（如 `50% @ T=0.7` + `50% @ T=0.3`）。
  3. 并发启动 $K$ 个相互隔离的初始容器，各跑完完整闭环直至任务结束或达到 `max_steps`。
  4. **不强制统一任何步骤**；保存所有 $K$ 条原始轨迹与归一化 JSONL。
  5. 若配置了 `incremental_layer_profile`，每条轨迹在首次检测到所有热路径落盘的步骤自动捕获 `setup_receipt.json`（只读探测，不修改容器状态）。
- **产出的真实拓扑**：
  - `grpo_cold.json`（$K$ 条独立无共享根路径）；
  - `tvcache_trie.json`（由 `build_topologies.py` 基于逐命令精确匹配自然收敛出的 LPM 前缀树，真实反映同策略前缀复用率，不人为注水）。

### 模式 B：`continuation` — 不改 Prompt 的真实检查点续采（Setup-Prefix GRPO & BPO / Tree-GRPO）

- **适用场景**：模拟 **Setup-Prefix GRPO**（环境构建 / 依赖安装完成后分叉 $K$ 路）以及 **BPO / Tree-GRPO**（在关键决策步或共享前缀分叉点创建状态快照并展开 $K$ 个子分支）。
- **执行流程**：
  1. **主干运行（Backbone Phase）**：从锁定初始镜像跑一条主干轨迹（或复用同一 campaign 内已采主干）。
  2. **Checkpoint 触发判定（任务无关，不依赖 `logprobs`）**：
     - `hotpath_ready`（Setup-Prefix 触发）：每步执行后在容器内只读检查 `manifest.json` 的 `incremental_layer_profile`（或 `--checkpoint-probe-cmd`）；一旦所有声明热路径均已落盘且 `size_bytes > 0`，将该步标为真实 `setup_boundary`；
     - `step_points` / `stage_boundary`（BPO 决策点触发）：在指定步号列表（如 `--fork-steps 6,14`）、按主干长度比例或按真实命令阶段转换边界（如构建完成、首次运行测试后）触发，在 `thinking: enabled` 与 `disabled` 下均稳定可用。
  3. **真实状态冻结（Container + Messages Snapshot）**：
     - 对当前容器执行 `docker commit` 生成临时不可变快照镜像（记录其 `checkpoint_image_digest`）；
     - 精确序列化当前完整 LLM 对话历史 `messages`（含所有历史 `reasoning_content`、tool calls 与 tool outputs）；
     - 若处于 Setup 边界，运行热路径探测并写入该 checkpoint 的基准 `setup_receipt.json`。
  4. **无篡改并行续采（Unmodified-Prompt Fan-Out）**：
     - 从该临时快照镜像启动 $K$ 个全新隔离容器；
     - 向 DeepSeek API 发送**逐字节完全一致的 `messages` 历史**（自然命中 DeepSeek 服务端 Context Caching，大幅降低续采输入成本），**严禁修改 System Prompt 或追加分支指令**；
     - 通过模型自身随机采样（`thinking="enabled"`，或 `thinking="disabled"` 下的 `temperature > 0`）驱动 $K$ 个分支独立续跑至结束。
  5. **完整路径归档**：每条子分支的规范化 JSONL 包含「完整主干前缀 `1..branch_step` + 自身续采后缀 `(branch_step+1)..N`」，并同步写入该分支的 `setup_receipt.json`（若经过 Setup 边界），从而 100% 满足 `validate_workloads.py` 对 `grpo_setup.json` 的逐路径核验要求！
  6. 采样结束自动清理临时 `docker commit` 镜像（仅保留摘要 digest 与 receipt 在元数据中，不占宿主机磁盘）。
- **产出的真实拓扑**：
  - `bpo_tree.json`（分叉节点带真实 `is_checkpoint=true`、`checkpoint_image_digest`）；
  - `grpo_setup.json`（当触发 `hotpath_ready` 且所有分支均通过 `setup_receipt.json` 校验时自动生成！）。

### 模式 C：`beam_mcts` — 迭代扩展–校验–剪枝–回溯采样（Multi-Gen Compaction & GC）

- **适用场景**：为论文中**多代分层写入、旧/新代共存、垃圾回收（GC）与后台整合（Compaction）**实验提供真实的多代树搜索工作负载（对应 MCTS / Beam Search Agent）。
- **执行流程**（由 Profile 参数 `depth_D`、`beam_width_B`、`fanout_K`、`steps_per_expand`、`backtrack_prob` 控制）：
  1. 从根节点（初始镜像）出发，当前活跃 Frontier 为 `[root]`。
  2. 在每一代 $d = 1 \dots D$：
     - 从当前保留的 `beam_width_B` 个节点出发，每个节点从其容器快照派生 `fanout_K` 个子容器，不改 Prompt 向前续跑 `steps_per_expand` 步（或直到终态）；
     - 对每个新产生的子节点执行 `docker commit` 冻结快照，并运行任务 Verifier（若无外部 Verifier，则使用通用进展信号：命令非零退出率 + 工作区状态变更 + 任务完成标志）打分；
     - 按得分保留 Top-$B$ 个活跃节点进入下一代，**剪枝（Prune）**其余节点（保留它们的轨迹日志用于回放时模拟死分支回收，释放其临时 Docker 快照）；
     - 若配置了 `backtrack_prob > 0`（或当前代所有子节点得分均低于父代），从祖先节点池中选择一个历史 Checkpoint 重新展开新分支，自然形成**跨代回溯 + 新旧同胞分支共存**的真实内存共享拓扑。
  3. 输出整棵搜索树（含所有存活叶路径与被剪枝路径，每条路径均有 `pruned_at_step` / `verifier_score` / `is_checkpoint: true` 标记）。
- **产出的真实拓扑**：
  - `mcts_tree.json`（真实多代树结构，区别于旧版静态启发式的 `mcts_chain.json`，节点包含真实 `is_checkpoint: true`、`validated: true`、`generation_depth`、`pruned: bool`、`verifier_score`）。

---

## 5. 数据记录、Schema 升级与拓扑隔离设计

为了与现有 `evaluation/workloads/` 基础设施无缝衔接，所有变更严格遵循**向后兼容、增量扩展**原则：

### 5.1 目录布局（零污染旧 Split）

对任意已执行在线采样的任务 `tasks/<task_id>/`：

```text
tasks/<task_id>/
├── manifest.json                          # 保留原有字段；增量维护可选 live_campaigns 摘要
├── provenance.json                        # 追加 split="live_llm" 记录（与 public_multi / legacy_exp3 共存）
├── validator.json                         # 追加经真实容器核验的 setup_evidence（指向 receipts/）
├── receipts/                              # [新增] 逐路径落盘凭据（< 4 KiB/文件），满足 validate_setup()
│   └── <campaign_id>/<rollout_id>.setup_receipt.json
├── trajectories/
│   ├── normalized/                        # 所有 split 的紧凑动作流（*.jsonl，单文件 < 950 KiB）
│   │   ├── <public_rollout_id>.jsonl      # [原样保留]
│   │   └── live__<campaign_id>__<rid>.jsonl   # [新增] 同策略在线采样轨迹
│   └── live_timing/                       # [新增] 独立 Think-Time / Cache Hit / 耗时 Sidecar
│       └── live__<campaign_id>__<rid>.timing.json
└── topologies/
    ├── grpo_cold.json                     # [原样保留] 仅由 public_multi 构建
    ├── tvcache_trie.json                  # [原样保留] 仅由 public_multi 构建
    ├── ...                                # [原样保留]
    └── live/                              # [新增] 严格按 campaign_id 隔离的同策略拓扑
        └── <campaign_id>/
            ├── campaign.json              # 记录策略模型、thinking/effort、Prompt 哈希、采样模式与复用率汇总
            ├── grpo_cold.json
            ├── tvcache_trie.json
            ├── bpo_tree.json              # Mode B 或存在真实分支时生成
            ├── grpo_setup.json            # Mode B/A 全部路径拥有已验证 setup_receipt 时生成
            └── mcts_tree.json             # Mode C 生成
```

完整大体积原始 LLM 交互记录（含完整 `reasoning_content`、原始 HTTP 响应、完整 stdout/stderr 与 `cost_summary.json`）统一写入 Git 忽略的：
`evaluation/workloads/.artifacts/live_sampling/<task_id>/<campaign_id>/<rollout_id>.raw.json`
并将其 SHA256 记录在 `provenance.json` 的 `raw_sha256` 与 `raw_cache_key` 中，满足 `--verify-raw` 离线重解析核验。

### 5.2 精确指标记录与 Sidecar 规范

- **`trajectory_step.schema.json` 保持 v1.0 零破坏**：
  - `tool`: 固定 `"bash"`；
  - `command`: 模型发出的原样命令字符串；
  - `cwd`: 执行前真实容器工作目录（绝对路径，绝不为 `null`）；
  - `expected_exit_code`: 真实容器退出码（整数，绝不为 `null`）；
  - `output_tokens`: 直接取 DeepSeek API 响应的 `usage.completion_tokens`（含思考 Token 与工具调用输出），`token_source` 强制为 `"exact"`，`token_basis` 为 `"assistant_turn_once"`（若单轮返回多个 tool call，首条记账、同轮后续标记 `"shared_turn_already_counted"`）；
  - `source_locator`: 指向 `.raw.json` 中的精确 turn/call 索引（如 `turn:3/call:0`）。
- **新增 `timing_sidecar.schema.json`**（存入 `trajectories/live_timing/*.timing.json`）：
  - 逐 `step_id` 记录：`api_latency_ms`（真实 DeepSeek API 思考+生成延迟，用于 Think-Time 建模）、`exec_latency_ms`（真实容器命令执行耗时）、`prompt_tokens`、`completion_tokens`、`reasoning_tokens`、`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`、`pricing_tier`（`"peak" | "off_peak"`）、`estimated_cost_usd`、`stdout_bytes`、`stderr_bytes`、`workspace_dirty_files_hint`（可选轻量统计）。
  - 下游 MicroVM 回放器既可按 `output_tokens`（固定 tok/s 归一化）也可直接按真实 `api_latency_ms` 复现 Think-Time。

### 5.3 `provenance.schema.json` 对 `live_llm_sample` 的严谨填充约定

不破坏现有正则约束（`revision` 为 40–64 位十六进制、`source_url` 为合法 URI、`raw_sha256` / `normalized_sha256` / `sequence_sha256` 为 64 位十六进制）：

- `split`: `"live_llm"`
- `source_kind`: `"live_llm_sample"`
- `repo_id`: `"live_llm/<campaign_id>"`
- `revision`: 64 位 SHA256，确定性计算自 `(container_image_digest, model_name, thinking_mode, reasoning_effort, system_prompt_sha256, task_prompt_sha256, tool_schema_sha256, sampling_mode)`，唯一锁定整个采样策略配置版本；
- `source_url`: DeepSeek API 端点规范化 URI（默认 `https://api.deepseek.com/v1`，脱敏，不含任何 query token）；
- `source_path`: `<task_id>/<campaign_id>/<rollout_id>.raw.json`；
- `parser`: `"live_deepseek_bash_v1"`；
- `raw_cache_key`: `live_sampling/<task_id>/<campaign_id>/<rollout_id>.raw.json`；
- `sampling_params`（结构化对象）包含：
  - `campaign_id`、`sampling_mode`（`independent` | `continuation` | `beam_mcts`）
  - `thinking`（`"enabled" | "disabled"`）、`reasoning_effort`（`"low" | "high" | "max" | null`）、`temperature`（`number | null`）、`rollout_index`、`system_fingerprint`（若 API 返回）、`max_steps`、`max_tool_output_bytes`
  - `system_prompt_sha256`、`task_prompt_sha256`、`tool_schema_sha256`
  - `container_image_ref`、`container_image_digest`、`network_isolated`
  - 分叉/搜索溯源字段（Mode B/C）：`parent_rollout_id`、`branch_step`、`checkpoint_image_digest`、`generation_depth`、`pruned_at_step`、`verifier_score`
  - `timing_sidecar_path`、`timing_sidecar_sha256`

### 5.4 `build_topologies.py` 与 `validate_workloads.py` 升级要点

1. **`build_topologies.py`**：
   - 新增 `--split {public_multi,live_llm,all}`（默认 `all`）与 `--campaign <campaign_id>`；
   - `public_multi` 与 `legacy_exp3` 逻辑**一行不动**，确保现有 18 任务输出逐字节一致；
   - 对 `live_llm`：按 `campaign_id` 分组，独立生成 `topologies/live/<campaign_id>/` 下的 `campaign.json`、`grpo_cold.json`、`tvcache_trie.json`，并根据模式与证据自动生成 `bpo_tree.json`、`grpo_setup.json`、`mcts_tree.json`；
   - `setup_topology()` 升级为支持按 `(traces, validator)` 作用域匹配，当同一 `campaign_id` 下所有 rollout 在同一 `boundary` 拥有经验证的 `setup_receipt.json` 且前缀 `action_key` 完全一致时，自动生成 `topologies/live/<campaign_id>/grpo_setup.json`；
   - `refresh_registry()` 保持 `real_trajectory_count`（`public_multi` 计数）与 `legacy_trajectory_count` 不变，新增可选只读统计 `live_trajectory_count` 与 `live_campaigns`（按 `campaign_id` 汇总条数、模型、thinking/effort、模式、前缀复用率、通过率）。
2. **`validate_workloads.py`**：
   - 对 `split == "live_llm"` 补齐全套严格校验（替代当前仅检查 `source_kind` 的占位逻辑）：
     - 校验 `campaign_id` 内所有轨迹的 `model_name`、`thinking`、`system_prompt_sha256`、`task_prompt_sha256`、`container_image_digest` **完全一致**（防混杂不同策略、防篡改分支 Prompt）；
     - 校验 Mode B/C 子分支的 `steps[0:branch_step]` 与其 `parent_rollout_id` 的 `action_key` 序列**逐条一致**（防伪造父子关系）；
     - 校验每步 `tool == "bash"`、`cwd is not None`、`expected_exit_code is not None`、`token_source == "exact"`；
     - 校验 `timing_sidecar_path` 存在、SHA256 一致、schema 合法且步数与 JSONL 严格一一对应；
     - 校验 `--verify-raw` 时可从 `.artifacts/live_sampling/` 原始 transcript 确定性重解析出完全相同的 JSONL 与 `timing.json`；
     - **密钥防泄露扫描**：对 `live_llm` 相关所有入库文件（JSONL、provenance、timing、receipts、topologies）执行敏感模式检测（`sk-`、`Bearer `、`api_key`、`DEEPSEEK_API_KEY`、`OPENAI_API_KEY`），命中即 FAIL；
     - 放开未来新增任务时的硬编码数量限制：增加 `--allow-extra-tasks`（或在新增任务登记到 `catalog.py` 后自动纳入），确保后续敲定最终 Workload 列表时无需改动校验器主逻辑。

---

## 6. CLI 设计与典型用法（任务无关）

### 6.1 统一采样命令 `live_sample_rollouts.py`

> 将 DeepSeek API Key 放置到本地 Git 忽略文件（如 `evaluation/workloads/deepseekAPI`）或导出 `DEEPSEEK_API_KEY` 后，即可直接运行（默认使用 `deepseek-flash` + `thinking: enabled` + `reasoning_effort=low`；高难任务只需改 `--model deepseek-v4-pro` 或 `--reasoning-effort high`）：

```bash
# 1. Mode A（主力配置）：deepseek-flash + Thinking 独立采样（Cold-Start GRPO + TVCache LPM Trie）
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task <any_task_id> \
  --mode independent \
  --profile evaluation/workloads/profiles/tvcache_indep_k8.json \
  --campaign-id <campaign_name> \
  --model deepseek-flash \
  --thinking enabled \
  --reasoning-effort low \
  --concurrency 4 \
  --max-cost-usd 2.0

# 2. Mode B（高难任务可选旗舰）：不改 Prompt 的真实检查点续采（Setup-Prefix GRPO / BPO）
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task <any_task_id> \
  --mode continuation \
  --profile evaluation/workloads/profiles/bpo_continue_k8.json \
  --campaign-id <campaign_name> \
  --checkpoint-trigger hotpath_ready \
  --model deepseek-v4-pro \
  --thinking enabled \
  --reasoning-effort low \
  --concurrency 4 \
  --max-cost-usd 3.0

# 3. Mode C：迭代扩展-校验-剪枝-回溯采样（MCTS / Beam Search）
python3 evaluation/workloads/tools/live_sample_rollouts.py \
  --task <any_task_id> \
  --mode beam_mcts \
  --profile evaluation/workloads/profiles/mcts_beam_d3_b2_k2.json \
  --campaign-id <campaign_name> \
  --model deepseek-flash \
  --thinking enabled \
  --reasoning-effort low \
  --concurrency 4

# 4. 断点续采与离线重建拓扑 + 严格验收
python3 evaluation/workloads/tools/live_sample_rollouts.py --resume --task <any_task_id> --campaign-id <campaign_name>
python3 evaluation/workloads/tools/build_topologies.py --task <any_task_id> --split all
python3 evaluation/workloads/tools/validate_workloads.py --strict --all --verify-raw
```

### 6.2 内置通用采样 Profile（与任务无关）

预置 4 份标准 JSON Profile 到 `evaluation/workloads/profiles/`（均可被 CLI 参数局部覆盖）：

| Profile 文件 | 对应模式 | 默认模型与思考策略 | 默认核心参数 | 产出拓扑 |
| --- | --- | --- | --- | --- |
| `tvcache_indep_k8.json` | `independent` | `deepseek-flash`, `thinking="enabled"`, `reasoning_effort="low"` | `num_rollouts=8`, `max_steps=40`, `max_tool_output_bytes=4096`, `step_timeout_sec=180` | `grpo_cold`, `tvcache_trie` |
| `tvcache_indep_k8_notk_temp.json` | `independent` | `deepseek-flash`, `thinking="disabled"` | `num_rollouts=8`, `temperature_schedule=[0.7,0.7,0.7,0.7,0.3,0.3,0.3,0.3]`, `max_steps=40` | `grpo_cold`, `tvcache_trie`（控温对照） |
| `bpo_continue_k8.json` | `continuation` | `deepseek-flash`, `thinking="enabled"`, `reasoning_effort="low"` | `fanout_k=8`, `checkpoint_trigger="hotpath_ready"`（可切 `step_points`）, `max_steps=40` | `bpo_tree`, `grpo_setup`（热路径确认时） |
| `mcts_beam_d3_b2_k2.json` | `beam_mcts` | `deepseek-flash`, `thinking="enabled"`, `reasoning_effort="low"` | `depth_d=3`, `beam_width_b=2`, `fanout_k=2`, `steps_per_expand=8`, `backtrack_prob=0.25` | `mcts_tree`, `tvcache_trie` |

---

## 7. Codex 分阶段执行计划与验收门禁

本阶段**只构建并验证采样器基础设施本身，不提前批量采集未敲定的最终论文 Workload**。全部工作分 4 个阶段，每阶段均带明确可机检的验收门禁：

### Phase 0：Schema、Profile 与任务契约落地
- **改动**：
  - 新增 `schema/sampling_profile.schema.json` 与 `schema/timing_sidecar.schema.json`；
  - 向后兼容更新 `schema/provenance.schema.json`（保留旧校验，补充 `live_llm_sample` 的 `sampling_params` 必填子键）与 `schema/topology.schema.json`（新增 `mcts_tree` 类型及可选 `checkpoint_image_digest` / `generation_depth` / `pruned` / `verifier_score` 字段）；
  - 新增 `profiles/{tvcache_indep_k8,tvcache_indep_k8_notk_temp,bpo_continue_k8,mcts_beam_d3_b2_k2}.json`。
- **门禁**：现有 `pytest evaluation/workloads/tools/tests/ -q`、`validate_workloads.py --strict --all` 与 `export_compat.py --check` 全部零回归通过。

### Phase 1：核心驱动实现（`deepseek_client.py` + `container_driver.py`）
- **改动**：
  - 实现 `deepseek_client.py`：面向 `https://api.deepseek.com/v1` 的 Chat Completions + Tool Calling（单 `bash` 工具）客户端，完整支持 `deepseek-flash` / `deepseek-v4-pro`、`extra_body.thinking` 开关与 `reasoning_effort`、Thinking 模式下自动剔除不支持的 `temperature`/penalty 参数、多轮 tool-call 中正确保留并回传 `reasoning_content`、本地 `deepseekAPI` 自动发现与 `git ls-files` 防追踪校验、指数退避重试（429/5xx）、精确解析 `usage`（含 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` / `reasoning_tokens`）、峰谷费率估算与 `--max-cost-usd` 预算软上限、脱敏日志；
  - 实现 `container_driver.py`：抽象 `ContainerDriver` 接口及 `DockerContainerDriver` 实现（容器启动、`--network none` 隔离、持久 `cwd` 命令执行与退出码采集、单步超时强杀、4 KiB 工具输出头尾截断、热路径 `setup_receipt.json` 只读探测、`docker commit` 快照与退出自动清理），同时提供 `MockContainerDriver` 供离线测试。
- **门禁**：新增单元测试覆盖超时处理、输出截断、退出码与 `cwd` 跟踪、多 tool call 单轮 token 去重计费、Thinking 模式参数过滤与 `reasoning_content` 回传、DeepSeek cache-hit 与峰谷费用计算、预算上限平滑停机、密钥防追踪/脱敏与临时快照清理。

### Phase 2：三模式采样引擎与拓扑/校验器升级
- **改动**：
  - 实现 `live_sample_rollouts.py`：完整实现 `independent`、`continuation`（严格锁定原 `messages` 零篡改）、`beam_mcts`（扩展-校验-剪枝-回溯）三种模式，支持幂等 `--resume`、`.artifacts/live_sampling/` 原始归档与 `cost_summary.json`、自动写 `trajectories/normalized/`、`trajectories/live_timing/`、`receipts/` 与 `provenance.json`；
  - 升级 `build_topologies.py`：按 `campaign_id` 输出 `topologies/live/<campaign_id>/`，打通 `grpo_setup.json` 与 `mcts_tree.json` 生成，保持旧 `public_multi` / `legacy_exp3` 拓扑逐字节不变；
  - 升级 `validate_workloads.py`：上线 `live_llm` 全套反作弊门禁（同策略与 `thinking` 配置一致性、零篡改父子前缀校验、exact token 检查、timing sidecar 哈希一致、密钥泄露扫描、`--verify-raw` 确定性重解析）。
- **门禁**：编写 `tools/tests/test_live_sampler.py`，在**完全离线临时目录**下用 `MockDeepSeekClient` + `MockContainerDriver` 跑通三种模式的完整闭环（含：断点续采、篡改子分支 Prompt 被校验器拒收、伪造共享前缀被拒收、泄露 `sk-` 密钥被拒收、有效 `setup_receipt` 成功生成 `grpo_setup.json`、`beam_mcts` 正确产生回溯与剪枝节点），全部用例 PASS。

### Phase 3：单任务轻量级端到端冒烟验证（不入库正式数据）
- **目标**：在最终 Workload 敲定前，等本地配置好 DeepSeek API Key 后，仅用**任意 1 个轻量本地容器镜像**（采样输出放入 `.artifacts/smoke_test/` 且不提交到正式 `tasks/`，使用 `deepseek-flash` + `thinking: enabled` + `reasoning_effort=low`，预算上限设为 `--max-cost-usd 0.10`）验证真实 Docker + 真实 DeepSeek API 闭环：
  - 验证 `independent`（$K=2$, `max_steps=5`）、`continuation`（主干 + $K=2$ 续采 + `docker commit` 快照清理 + 验证 DeepSeek Context Caching 命中统计）、`beam_mcts`（$D=2, B=1, K=2$）三模式真机跑通；
  - 验证退出后宿主机无残留容器与临时 `docker commit` 镜像；
  - 跑通全仓库门禁：`pytest`、`validate_workloads.py --strict --all`、`export_compat.py --check`、`check_git_contents.py --index`。

---

## 8. 下游衔接说明（等待最终 Workload 敲定后执行）

本采样器升级完成后，一旦团队最终敲定论文的正式 Workload 列表：

1. 只需确认本地密钥文件就绪（如 `evaluation/workloads/deepseekAPI`），并为每个入选任务确认三项内容：**固定 OCI 镜像** + **任务 `prompt.md`** + **验收器 `validator.json`**；
2. 建议在 DeepSeek **非高峰时段**（享 50% 费率）批量运行：常规任务用主力 `deepseek-flash` + `thinking: enabled` (`effort=low/high`)，极难 SWE/编译任务按需切 `deepseek-v4-pro`；无需改写采样器代码，直接套用同一批 `profiles/*.json` 即可产出全部同策略 `live_llm` 轨迹、真实 `setup_receipt.json` 与四类拓扑（`grpo_cold`、`grpo_setup`、`tvcache_trie`、`bpo_tree`、`mcts_tree`）；
3. `export_compat.py` 将在后续按需增加 `--split live_llm --campaign <id>` 导出开关，无缝对接 MicroVM / IncrementalDAX 回放框架。
