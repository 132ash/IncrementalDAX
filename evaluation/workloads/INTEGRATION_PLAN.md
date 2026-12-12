> 本文件为 v1 历史方案。现行采样和回放入口见 [工作负载说明](README.md)。

# `evaluation/workloads/` 统一 Workload 整合与公开多轨迹采样执行计划（Codex 任务书）

> **本文用途**：这是一份面向 **Codex 自主执行** 的端到端工程计划书。目标是把目前分散在 `moti/experiments/exp3-RL-fork/workloads/`、`evaluation/AgentSandboxBench/configs/workloads/` 与 `docs/evaluation/workload.md` 中的全部 **18 项真实 Agent 任务** 统一整合到 `evaluation/workloads/`，形成标准化、可溯源、向后兼容的实验工作负载仓库，直接支撑 [`docs/evaluation/02-evaluation-guide.md`](../../docs/evaluation/02-evaluation-guide.md) 中的论文评估矩阵。

---

## 0. 执行铁律（Codex 必须严格遵守的硬约束）

1. **核心铁律 — 严禁编造 Rollout 分支树（No-Fabrication Rule）**：
   - **禁止**人工手写假分支命令、**禁止**用脚本通过微调参数/随机删改步骤来“伪造”多条分支轨迹、**禁止**在真实轨迹中人为插入不存在的公共前缀；
   - 所有多分支 Rollout（GRPO / BPO / TVCache 前缀树 / MCTS）必须**直接采样自公开真实 LLM 轨迹库**，每一条动作、每一个分叉节点都必须在 `provenance.json` 中精确溯源到上游公开数据集（repo、revision/commit、原始文件、模型名、SHA256）；
   - 如果某任务在公开库中确实不足 $G$ 条真实轨迹（例如仅找到 1 条公开轨迹），**严禁凑数或合成假分支**——必须按 §2.3 的透明降级规范如实标注 `multi_trajectory_status`，并自动登记到 `LIVE_SAMPLING_TODO.md`。
2. **保护已有目录零破坏**：
   - **严禁修改** `moti/`、`idaxfs/`、`baselines/` 下的任何现有文件；
   - 对 `evaluation/AgentSandboxBench/` 保持只读读取与兼容桥接（仅在确认不影响 `bash scripts/check-platform-offline.sh` 的前提下新增指向 `evaluation/workloads/` 的只读适配器，或通过 `export_compat.py` 生成兼容视图）。
3. **严格遵守仓库 Git 卫生与 1 MiB 文件上限**：
   - 必须通过 `python3 idaxfs/scripts/check_git_contents.py --index`；
   - 单个入库文件**严格小于 `1 MiB`**（大体积原始日志、模型权重、数据集、OCI 镜像、tar 包一律放本地缓存目录，仅在仓库内提交轻量规范化动作 JSONL + `assets.lock.json` 的 SHA256/URL 锁文件）。
4. **保留已有 3 个测试任务的 100% 历史回归兼容性**：
   - `pydata__xarray-6992`、`sphinx-doc__sphinx-7590`、`prettier__prettier-6604` 必须完整保留原 `moti/experiments/exp3-RL-fork/workloads/` 冻结的 7-rollout 资产作为 `legacy_exp3` 切分（动作命令与 `actions.tsv` 逐字节一致），确保既有 `IDAX_sandbox/scripts/paper_eval/` 复现零回归；同时新增 `public_multi` 切分承载从公开多轨迹库采样的更多真实轨迹。

---

## 1. 整合对象全量清单（共 18 项，分三组按优先级推进）

| 分组 | 优先级 | `task_id` | Benchmark | 当前仓库已有资产 | 目标 Rollout 角色（对应 §E.1–§E.3） |
| :--- | :---: | :--- | :--- | :--- | :--- |
| **Group A**<br/>*(已测 3 项)* | **P0** | `pydata__xarray-6992` | SWE-bench Verified | `moti/.../xarray-6992-rl-fork/` + `AgentSandboxBench/configs/workloads/pydata__xarray-6992.json` | 保留 `legacy_exp3` + 采公开多轨迹（Exp-1a BPO 主矩阵 + Exp-1b 基础锚点） |
| | **P0** | `prettier__prettier-6604` | SWE-PolyBench | `moti/.../prettier-6604-rl-fork/` + `AgentSandboxBench/configs/workloads/prettier__prettier-6604.json` | 保留 `legacy_exp3` + 采公开多轨迹（Exp-1a Online TVCache 主矩阵） |
| | **P0** | `sphinx-doc__sphinx-7590` | SWE-bench | `moti/.../sphinx-7590-rl-fork/` + `AgentSandboxBench/configs/workloads/sphinx-doc__sphinx-7590.json` | 保留 `legacy_exp3` + 采公开多轨迹（历史三仓库完整兼容回归） |
| **Group B-1**<br/>*(Tier 1 核心 6 项)* | **P0** | `large-scale-text-editing` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/large-scale-text-editing.json` + `external-text-editing-light.json` | 大单文件（100 万行 CSV）页级写私有化（Exp-1a BPO） |
| | **P0** | `reshard-c4-data` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/reshard-c4-data.json` + `external-c4-light.json` | 万级小文件共享输入 + 私有输出（Exp-1a Online TVCache + Exp-2 混部） |
| | **P0** | `apache__logging-log4j2` | EnvBench (JVM) | `AgentSandboxBench/configs/workloads/apache__logging-log4j2.json` + `external-*-measured.json` | 运行期安装 JDK17/Maven 增量王牌 #1（Exp-1a Setup-Prefix GRPO + Exp-1b 锚点） |
| | **P0** | `hf-model-inference` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/hf-model-inference.json` + `external-*-measured.json` | 运行期 `mmap` 权重 + 后台服务增量王牌 #2（Exp-1a Setup-Prefix GRPO + Exp-1b 锚点） |
| | **P0** | `mozilla__pdf.js-20957` | RepoLaunch | `AgentSandboxBench/configs/workloads/mozilla__pdf.js-20957.json` + `external-*-measured.json` | 运行期 `npm ci` + 构建产物增量共享（Exp-1a Setup-Prefix GRPO） |
| | **P0** | `train-fasttext` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/train-fasttext.json` | 最高缓存工作集（598.9 MiB）+ 预处理增量共享（Exp-1a Setup-Prefix GRPO） |
| **Group B-2**<br/>*(ASB 已注册 5 项)* | **P1** | `count-dataset-tokens` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/count-dataset-tokens.json` + `external-*-measured.json` | 运行期下载数据集与 Tokenizer 纯净对照（Tier 2 专项） |
| | **P1** | `build-cython-ext` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/build-cython-ext.json` + `external-cython-light.json` | Python/Cython 编译备选（Tier 1 备选） |
| | **P1** | `compile-compcert` | Terminal-Bench 2.1 | `AgentSandboxBench/configs/workloads/compile-compcert.json` + `external-*-measured.json` | 重型编译器工具链长时构建（OCaml/Coq/C，318 步） |
| | **P1** | `django__django-16819` | SWE-bench Verified | `AgentSandboxBench/configs/workloads/django__django-16819.json` + `external-django16819-light.json` | SWE-bench Verified 补充多轨迹验证 |
| | **P1** | `matplotlib__matplotlib-24177` | SWE-bench Verified | `AgentSandboxBench/configs/workloads/matplotlib__matplotlib-24177.json` + `external-matplotlib24177-light.json` | 科学计算 SWE 补充多轨迹验证 |
| **Group C**<br/>*(待新接入 4 项)* | **P1** | `caffe-cifar-10` | Terminal-Bench 2.1 | 见 `docs/evaluation/workload.md` #14（尚未在 ASB 注册） | **多代演化与真实 MCTS 核心任务**（C++ 编译 + 500 iter 训练 checkpoint） |
| | **P1** | `duckdb__duckdb-23413` | RepoLaunch | 见 `docs/evaluation/workload.md` #9（尚未在 ASB 注册） | C++/CMake 重型高写放大压力测试（Tier 2 专项） |
| | **P2** | `write-compressor` | Terminal-Bench 2.1 | 见 `docs/evaluation/workload.md` #12（Issue #281） | C/Rust 工具链缓存观察（补充） |
| | **P2** | `build-pov-ray` | Terminal-Bench 2.1 | 见 `docs/evaluation/workload.md` #15（T1 公开轨迹） | C/C++ 源码构建 + 渲染（补充） |

---

## 2. 公开多轨迹库采样协议（核心：不编造分支树）

### 2.1 权威公开多轨迹数据源清单（按 Benchmark 分类）

Codex 编写的 `fetch_public_trajectories.py` 应优先从以下**公开、可审计的轨迹仓库**按 `task_id` / `instance_id` 检索同一任务的多个真实运行实例（不同模型、不同温度/reasoning effort、不同 trial，**自然保留成功与失败探索轨迹**）：

| 适用任务类别 | 优先公开数据集（HuggingFace / GitHub） | 采集说明 |
| :--- | :--- | :--- |
| **SWE-bench / Verified / PolyBench**<br/>(`xarray-6992`, `sphinx-7590`, `prettier-6604`, `django-16819`, `matplotlib-24177`) | 1. `SWE-Gym/OpenHands-Sampled-Trajectories` (HF)<br/>2. `SWE-bench/SWE-smith-trajectories` (HF)<br/>3. `togethercomputer/CoderForge-Preview-32B-SWE-Bench-Verified-Evaluation-trajectories` (HF)<br/>4. `JetBrains-Research/SWE-TaskFlow-SWE-Bench-Pro-Trajectories` (HF)<br/>5. `hngl/swebench-verified-sample-100-Qwen3-30B-eval` (HF)<br/>6. `SWE-bench/experiments` (GitHub 官方公开各模型 `trajs/` 日志) | 按 `instance_id` 精确匹配；同一 `instance_id` 可跨多个公开模型/trial 聚合采集 **8–16 条**真实完整轨迹。对已有 3 项，原始 DeepSeek 采样保留在 `legacy_exp3`，公开库采样放在 `public_multi`。 |
| **Terminal-Bench 2.1**<br/>(`large-scale-text-editing`, `reshard-c4-data`, `hf-model-inference`, `train-fasttext`, `count-dataset-tokens`, `build-cython-ext`, `caffe-cifar-10`, `compile-compcert`, `write-compressor`, `build-pov-ray`) | 1. `Lottolabs/terminal-bench-2.1-qwen3.8-27b-traces` (HF，含多档 reasoning effort 与多次 trial)<br/>2. `TberiusJunyao/T1-Terminal-Bench-2.1-Trajectories` (HF)<br/>3. `openguardrails/terminal-bench-2.1-deepseek-v4-flash-trajectories` (HF)<br/>4. `yoonholee/terminalbench-trajectories` (HF)<br/>5. `RyanShen30/AgentSandboxWorkloadResults` (GitHub, commit `cbe767b2aa23ceb59875b1cb0a7a6141c749312a`，ASB 已验证基线)<br/>6. `harbor-framework/terminal-bench-2-1` (GitHub 官方任务与 Dockerfile) | 跨上述多个公开模型/trial 源按 `task_id` 聚合同任务的真实 trial（例如每个任务可获得来自 Qwen3.8 多档 effort + T1 + DeepSeek-V4 + ASB 固定输入的 4–12 条完全真实的执行轨迹）。 |
| **EnvBench (JVM)**<br/>(`apache__logging-log4j2`) | 1. `JetBrains-Research/EnvBench-trajectories` (HF, rev `4ffd02bed0f39fd87bffe3be7edf2440aba16cd1`)<br/>2. `RyanShen30/AgentSandboxWorkloadResults` | 扫描 `jvm/` 下**全部 agent/model 子目录**（不仅限于 `bash_agent-4o`），聚合同一 `apache__logging-log4j2@204d8251...` 快照的跨模型真实修复轨迹。 |
| **RepoLaunch**<br/>(`mozilla__pdf.js-20957`, `duckdb__duckdb-23413`) | 1. `SWE-bench-Live/RepoLaunch-trajectory-archive` (GitHub)<br/>2. `SWE-bench-Live` 公开评测/构建轨迹与 `RyanShen30/AgentSandboxWorkloadResults` | 提取真实 `setup.log` / 轨迹作为可复现构建轨迹，并检查同 repo/同 commit 是否存在多条公开探索轨迹。 |

### 2.2 如何从真实多轨迹“零编造”地构建 4 类 Rollout 拓扑？

由 `evaluation/workloads/tools/build_topologies.py` **完全确定性地**从同一 `task_id` 的 $K$ 条规范化真实轨迹生成拓扑 JSON（禁止随机编造任何命令）：

1. **`grpo_cold.json`（Mode 1a：Cold-Start GRPO）**：
   - 直接选取同一 `task_id` 下去重（按命令序列 SHA256）后的 $G \le K$ 条不同真实轨迹并行执行（优先覆盖“成功 + 失败探索”的真实分布，不人为只挑成功轨迹）。
2. **`tvcache_trie.json`（Mode 3：Online TVCache 动态前缀树）**：
   - 对这 $K$ 条真实轨迹的规范化命令键（去首尾空白与无关注释，**执行时仍使用原始命令字符串**）构建**精确最长公共前缀树（LPM Trie）**；
   - 自动统计并记录真实前缀复用指标：`unique_steps / total_steps`、`max_shared_prefix_depth`、`branching_nodes`；有多少真实前缀重合就复用多少，绝不造假。
3. **`bpo_tree.json`（Mode 2：BPO / Tree-GRPO）**：
   - **优先策略**：直接在 `tvcache_trie.json` 中选取真实扇出度 $\ge 2$ 的自然分叉节点作为 BPO 切点；
   - **已有 3 任务兼容策略**：对 Group A 3 项，同时保留原 `moti/experiments/exp3-RL-fork/workloads/*/rollouts.json` 的真实 DeepSeek 分叉树作为 `legacy_exp3_bpo.json`。
4. **`grpo_setup.json`（Mode 1b：Setup-Prefix GRPO，专用于运行期增量构建/ML 任务）**：
   - 仅当任务轨迹明确包含“环境搭建 / 下载权重 / 数据预处理 / 依赖安装”前置阶段（如 `log4j2` 装完 JDK、`hf-model-inference` 下完 `model.safetensors`、`pdf.js` 跑完 `npm ci`、`train-fasttext` 完成数据准备）时生成；
   - 前置 Setup 段与切点步号 `setup_checkpoint_step` 必须来自真实轨迹并经 `validator` 确认增量热点路径已落盘（与 `AgentSandboxBench` 的 `incremental_layer_profile` 对齐）；后续并行分支后缀必须来自**同一任务的真实不同公开轨迹**（或按 §2.3 诚实标明待真机 LLM 采样）。
5. **`mcts_chain.json`（Mode 4：多代演化 / MCTS）**：
   - 优先从长轨迹任务（如 `caffe-cifar-10`、`compile-compcert`）的自然阶段里程碑（解压 → 配置 → 编译 → 迭代训练 checkpoint）或 SWE 多轮修复-测试-回退轨迹中提取真实多代链；每条边显式携带 `source_trajectory_id` 与 `step_range: [start, end]`。

### 2.3 公开轨迹数量不足时的诚实降级规范（绝不允许编造！）

| 公开库实采去重轨迹数 $K$ | `manifest.json` 必须写入的 `multi_trajectory_status` | 允许生成的拓扑 | 后续处理 |
| :---: | :--- | :--- | :--- |
| $K \ge 8$ | `"public_multi_complete"` | 全部适用拓扑（$G \le K$，真实前缀树与分叉树） | 直接进入主实验矩阵 |
| $2 \le K \le 7$ | `"public_multi_partial"` | 仅按**实际条数 $K$** 生成拓扑（严禁复制凑到 8 条！） | 可先跑 $K$ 并发，同步登记至 `LIVE_SAMPLING_TODO.md` |
| $K = 1$ | `"single_public_trace_only"` | 仅生成 `single_trace.json`（若为增量环境任务可额外标记 `setup_checkpoint_step`） | 自动追加到 `LIVE_SAMPLING_TODO.md`，注明需通过固定开源模型（如 vLLM/DeepSeek API，固定 prompt + seed + 保存完整原始 transcript）真实补充采样，**绝不手工编造假分支** |

---

## 3. `evaluation/workloads/` 标准目录布局与 Canonical Schema (v1)

```text
evaluation/workloads/
├── README.md                          # 目录说明、快速使用与最新整合进度摘要
├── INTEGRATION_PLAN.md                # 本计划书（Codex 执行规范）
├── LIVE_SAMPLING_TODO.md              # 自动生成：公开库不足 8 条真实轨迹的任务清单（零编造审计）
├── registry.json                      # 全部 18 项任务的总索引（含分组、tier、状态、轨迹数与兼容映射）
├── schema/
│   ├── manifest.schema.json           # manifest.json 严格 JSON Schema
│   ├── provenance.schema.json         # provenance.json 严格 JSON Schema（强制溯源字段）
│   ├── trajectory_step.schema.json    # normalized/*.jsonl 单步动作 Schema
│   └── topology.schema.json           # topologies/*.json 统一 DAG/Tree Schema
├── tools/
│   ├── common.py                      # 路径、哈希、命令规范化与 1 MiB 文件大小检查
│   ├── import_legacy_exp3.py          # 无损迁入 moti 已有 3 项任务（逐字节校验 actions.tsv）
│   ├── import_asb_registry.py         # 对齐导入 AgentSandboxBench/configs/workloads/*.json (14 项)
│   ├── fetch_public_trajectories.py   # 从 HF / GitHub 公开多轨迹库按 task_id 采样、解析与写 provenance
│   ├── build_topologies.py            # 从真实轨迹确定性构建 LPM Trie / GRPO / BPO / MCTS 拓扑
│   ├── export_compat.py               # 导出面向 IDAX_sandbox/paper_eval 与 AgentSandboxBench 的兼容桥接文件
│   ├── validate_workloads.py          # 全量 Schema、Provenance、无编造断言、1 MiB 上限离线门禁
│   └── tests/                         # 离线单元测试（用轻量 fixture 测解析、Trie 构建与防编造检查）
└── tasks/
    ├── pydata__xarray-6992/
    │   ├── manifest.json              # 任务元数据（兼容 ASB + moti 字段超集）
    │   ├── provenance.json            # 全部轨迹上游来源、commit/rev、模型、SHA256
    │   ├── assets.lock.json           # 离线镜像 digest、外部资产 URL/SHA256 与本地缓存相对键
    │   ├── validator.json             # 确定性验收规则（exit vector / patch / test oracle / hash）
    │   ├── trajectories/
    │   │   ├── legacy_exp3/           # （仅 Group A）完整保留原 exp3 7 条轨迹与 segments/*/actions.tsv
    │   │   └── normalized/            # 统一格式真实轨迹：<rollout_id>.jsonl（单文件 < 1 MiB）
    │   └── topologies/
    │       ├── grpo_cold.json
    │       ├── bpo_tree.json
    │       ├── tvcache_trie.json
    │       └── legacy_exp3_rollouts.json  # （仅 Group A）与原 rollouts.json 100% 语义等价
    ├── prettier__prettier-6604/
    ├── sphinx-doc__sphinx-7590/
    ├── large-scale-text-editing/
    ├── reshard-c4-data/
    ├── apache__logging-log4j2/
    ├── hf-model-inference/
    ├── mozilla__pdf.js-20957/
    ├── train-fasttext/
    └── ...（覆盖 Group B-2 与 Group C 共 18 项）
```

### 3.1 核心 Schema 关键字段约定

1. **`manifest.json`**（超集兼容 `AgentSandboxBench/configs/workloads/*.json` 与 `moti/*/task.json`）：
   - 必填：`schema_version` (`"1.0"`), `task_id`, `group` (`"A" | "B1" | "B2" | "C"`), `tier` (`1 | 2 | 3`), `category` (`"swe" | "data-io" | "env-build" | "ml-runtime" | "compiler"`), `benchmark`, `language`, `image` (`reference`, `digest`, `digest_type`), `resources` (`memory_mib`, `vcpus`, `disk_gib_hint`), `incremental_layer_profile` (list of hot paths), `setup_checkpoint_step` (int or null), `multi_trajectory_status`, `real_trajectory_count`, `recommended_primary_rollout`, `eligible_rollouts`, `asb_config_ref` (原 ASB 配置相对路径或 null), `legacy_moti_ref` (原 moti 路径或 null)。
2. **`provenance.json`**（**防编造核心审计文件**）：
   - 每条 `rollout_id` 必须有独立条目：`source_kind` (`"public_hf_dataset" | "public_github_repo" | "legacy_moti_deepseek_sample" | "live_llm_sample"` — **Schema 枚举明确禁止 `"synthetic"` / `"handcrafted"`**)、`repo_id`、`revision`、`source_path`、`model_name`、`sampling_params`、`raw_sha256`、`normalized_sha256`、`step_count`、`upstream_passed` (`true | false | null`)、`fetched_at`。
3. **`trajectories/normalized/<rollout_id>.jsonl`**（每行一个动作）：
   ```json
   {
     "step_id": 1,
     "tool": "bash",
     "command": "git status && pytest xarray/tests/test_dataset.py -k reset_index",
     "cwd": "/testbed",
     "expected_exit_code": 0,
     "output_tokens": 184,
     "token_source": "exact",
     "source_turn_index": 3
   }
   ```
   - 若工具为文件写入（如 Terminal-Bench `write`），使用 `"tool": "write_file"`, `"path": "..."`, `"content_sha256": "..."`, `"content_inline"`（或小文本直接内联，保证整个 `.jsonl` 远小于 1 MiB）；
   - **`output_tokens` 字段极其关键**：直接供宿主 `ThinkTimeInjector` 按真实 token 数计算确定性 Think-Time，优先读原始日志 `usage.completion_tokens`（`"token_source": "exact"`），若上游日志未记录 usage 则按 assistant 回复字符数 $/ 4$ 估算并明确标 `"token_source": "char_estimated"`。
4. **`topologies/<mode>.json`**（统一 DAG / Tree 描述）：
   - 包含 `topology_kind`、`task_id`、`source_rollouts`、`nodes`（每个 node 含 `node_id`, `parent_id`, `rollout_id`, `step_range: [start, end]`, `is_checkpoint`, `is_setup_boundary`, `source_provenance_id`）与 `stats`（`total_steps`, `unique_steps`, `prefix_reuse_ratio`, `max_depth`, `max_fanout`）。

---

## 4. 分阶段 Codex 执行任务书（Phase 0 → Phase 4）

### Phase 0：搭建规范 Schema、公共工具与离线测试
- **任务**：
  1. 在 `evaluation/workloads/schema/` 落盘 4 份 JSON Schema；
  2. 实现 `evaluation/workloads/tools/` 下的核心脚本：
     - `common.py`（哈希、规范化、1 MiB 检查）；
     - `validate_workloads.py`（支持 `--strict`：校验 JSON Schema、检查 `provenance.json` 中不存在任何无来源/手编条目、检查 `topologies/*.json` 每条边均能回溯到真实 `normalized/*.jsonl` 步号范围、检查单文件 `< 950 KiB` 留出安全余量）；
     - `build_topologies.py`（实现 LPM Trie、`grpo_cold`、`bpo_tree`、`grpo_setup`、`mcts_chain` 确定性构建，绝不生成未在 `normalized/` 出现过的命令）；
  3. 在 `evaluation/workloads/tools/tests/` 编写 pytest 离线单测（覆盖 Trie 合并、防编造校验拦截、1 MiB 拦截与 schema 校验）。
- **验收门禁**：`pytest evaluation/workloads/tools/tests/` 100% 通过。

### Phase 1：无损迁入 Group A（已测的 3 项 SWE 任务）+ 扩展公开多轨迹
- **任务**：
  1. 实现 `import_legacy_exp3.py`，从 `moti/experiments/exp3-RL-fork/workloads/{xarray-6992,sphinx-7590,prettier-6604}-rl-fork/` 导入原始 `task.json`、`rollouts.json`、`segments/*/actions.tsv`、`agent-sampling.json` 到 `evaluation/workloads/tasks/<task_id>/trajectories/legacy_exp3/`，并与 `evaluation/AgentSandboxBench/configs/workloads/{pydata__xarray-6992,sphinx-doc__sphinx-7590,prettier__prettier-6604}.json` 对齐生成 `manifest.json`；
  2. 运行 `fetch_public_trajectories.py` 从 §2.1 所列 SWE 公开多轨迹库为这 3 个 `instance_id` 采集 `public_multi` 真实轨迹（目标每任务 $\ge 8$ 条去重真实轨迹，不足则按 §2.3 诚实标注）；
  3. 运行 `build_topologies.py` 生成真实 `grpo_cold.json`、`bpo_tree.json`、`tvcache_trie.json` 并保留 `legacy_exp3_rollouts.json`；
  4. 核验 `export_compat.py` 导出的旧格式 `segments/*/actions.tsv` 与 `moti/` 原始文件 **SHA256 逐字节一致**。
- **验收门禁**：`python3 evaluation/workloads/tools/validate_workloads.py --strict --group A` 通过 + 逐字节兼容校验 0 diff。

### Phase 2：整合 Group B-1（Tier 1 核心 6 项外部任务）
- **任务**：
  1. 实现 `import_asb_registry.py`，读取 `evaluation/AgentSandboxBench/configs/workloads/` 与 `configs/external-*-measured.json` 的固定镜像 digest、内存预算、validator 和离线资产清单，生成 6 项任务的 `manifest.json`、`assets.lock.json` 与 `validator.json`：
     - `large-scale-text-editing`、`reshard-c4-data`、`apache__logging-log4j2`、`hf-model-inference`、`mozilla__pdf.js-20957`、`train-fasttext`；
  2. 运行 `fetch_public_trajectories.py` 从 §2.1 对应公开多轨迹库（Terminal-Bench 2.1 多模型轨迹库、EnvBench-trajectories 全模型目录、RepoLaunch 归档与 `RyanShen30/AgentSandboxWorkloadResults`）采样真实多轨迹并写完整 `provenance.json`；
  3. 对每个任务运行 `build_topologies.py`，对增量型任务核对 `setup_checkpoint_step` 与 `incremental_layer_profile`；轨迹数不足 8 条的任务按 §2.3 诚实写入 `multi_trajectory_status` 并自动生成 `LIVE_SAMPLING_TODO.md`（**严禁编造假分支**）。
- **验收门禁**：`python3 evaluation/workloads/tools/validate_workloads.py --strict --group B1` 通过。

### Phase 3：整合 Group B-2（ASB 其余 5 项）与 Group C（`workload.md` 其余 4 项，优先 `caffe-cifar-10` & `duckdb__duckdb-23413`）
- **任务**：
  1. 用 `import_asb_registry.py` + `fetch_public_trajectories.py` 补齐 Group B-2（`count-dataset-tokens`、`build-cython-ext`、`compile-compcert`、`django__django-16819`、`matplotlib__matplotlib-24177`）；
  2. 为 Group C 新增 `caffe-cifar-10`、`duckdb__duckdb-23413`、`write-compressor`、`build-pov-ray` 的 `manifest.json`（固定官方 Dockerfile/OCI 来源与资源预算）、公开轨迹采样与 `provenance.json`；
  3. 重点为 `caffe-cifar-10` 构建真实多阶段 `mcts_chain.json` / 多代演化检查点描述，支撑 `02-evaluation-guide.md` §E.3 的真实长链 Compaction 实验；
  4. 生成汇总 `evaluation/workloads/registry.json` 与最新 `LIVE_SAMPLING_TODO.md`。
- **验收门禁**：`python3 evaluation/workloads/tools/validate_workloads.py --strict --all` 通过。

### Phase 4：兼容桥接、仓库卫生与全量离线回归验收
- **任务**：
  1. 实现 `export_compat.py --check` 确认导出格式与 `IDAX_sandbox/scripts/paper_eval/`、`evaluation/AgentSandboxBench/` 完全兼容；
  2. 更新 `evaluation/workloads/README.md` 中的统计表（每个任务的真实采样条数、来源模型分布、真实前缀复用率与 `multi_trajectory_status`）；
  3. 运行全套离线验收命令：
     ```bash
     pytest evaluation/workloads/tools/tests/
     python3 evaluation/workloads/tools/validate_workloads.py --strict --all
     (cd evaluation/AgentSandboxBench && bash scripts/check-platform-offline.sh)
     python3 idaxfs/scripts/check_git_contents.py --index
     ```
- **最终交付标准**：
  - 全部 18 项任务在 `registry.json` 有清晰登记与完整 `provenance.json`；
  - 0 条人工编造或脚本合成的假分支；
  - 所有单文件严格小于 `1 MiB`，`check_git_contents.py` 0 违规；
  - `AgentSandboxBench` 离线回归与 `moti` 3 项历史任务逐字节兼容全部通过。

---

## 5. 给 Codex 的网络/环境降级提示

- 若执行环境无法直连 HuggingFace 或 GitHub（或遇限流）：
  1. 优先复用本地已缓存目录（`evaluation/AgentSandboxBench/.artifacts/`、本地 `AgentSandboxWorkloadResults` 副本、以及 `moti/` 原始文件）；
  2. 编写可断点续传的 `fetch_public_trajectories.py`（支持 `--hf-mirror` / `--local-cache-dir` / `--offline-only`），并在拉取失败的任务上明确标记 `"fetch_pending_network"` 而非跳过或用假数据填充；
  3. 先把 Phase 0、Phase 1（本地资产部分）与 Phase 2/3 的元数据框架及离线测试全部跑通，再联网执行一次全量 `fetch_public_trajectories.py` + `build_topologies.py` + `validate_workloads.py --strict --all`。
