# AgentSandboxBench 原独立仓库整合计划

> 本计划属于并入 IncrementalDAX 之前的独立仓库，文中的分支、脚本清单和管理命令只用于历史追溯。执行结果见[精简验收记录](CONSOLIDATION_STATUS.md)，导入版本见[来源记录](PROVENANCE.md)。

> **本文定位**：面向 **Codex** 编写的可直接执行仓库治理计划，解决 `evaluation/AgentSandboxBench` 当前两大痛点：
> 1. **多分支分散**：有效的新 Workload 适配与轻量 C 采集器散落在未合入分支 `origin/feat/agentenv-five-workloads` 中，同时存在多条已过时或一次性分析分支；
> 2. **目录高度冗杂**：`scripts/` 下堆积了 **309 个文件**（其中 `290` 个 `.py`，有 `96` 个连 `tests/` 都完全不可达），混杂大量 `TrEnv-X`、`Exp1/Exp2` 及 11 月一次性 `study/*` 诊断/探针/校准脚本。
>
> **执行顺序建议**：**先执行本计划（Step 0：合分支 + 瘦身至干净单主干 `main`），再执行 [NEXT_EVALUATION_PLATFORM_PLAN.md](./NEXT_EVALUATION_PLATFORM_PLAN.md)（M1–M6）**。这样既能让后续开发的代码面缩小 **70%+**，又能直接复用 `feat/agentenv-five-workloads` 里**已经适配完成的 `log4j2`、`hf-model-inference`、`pdf.js`、`count-dataset-tokens`、`compile-compcert` 与 `guest_meminfo_light.c`**，免去大量重复劳动！

---

## 1. 现状实测审计：全部分支与 309 个脚本盘点

### 1.1 全部 6 条远端分支处置决议

经对 `evaluation/AgentSandboxBench` 仓库实测（`git branch -r --merged/--no-merged main` 与 `git diff --stat`），各分支状态与处理策略完全明确：

| 远端分支 | 最新 Commit | 相对 `main` 状态 | 有效内容评估 | 处置决议 |
| :--- | :---: | :--- | :--- | :--- |
| **`origin/main`** | `a25b90a` | 当前主干 | 已清理 1,932 个旧研究日志，保留离线平台与 3 SWE + 5 外部任务，但 `scripts/` 仍遗留 309 个脚本 | **唯一目标主干**（在其上收拢有效改动并精简） |
| **`origin/feat/agentenv-five-workloads`** | `d0987e6` | **未合入**（分叉自 `07f9e6f`） | **极高价值！** 包含 5 个新外部任务适配（`apache__logging-log4j2`、`hf-model-inference`、`mozilla__pdf.js-20957`、`count-dataset-tokens`、`compile-compcert`）、C 轻量采集器 `guest_meminfo_light.c`、单测 `test_external_five.py` 及监控修复；但同时夹带 ~4.5 万行大 SVG 与原始 audit 日志 | **择优选择性合入 `main`**（只合入代码/配置/单测与精简摘要，**严禁带入大 SVG 与原始日志**） |
| **`origin/analysis/seven-sandbox-sampling`** | `f97cb1d` | 未合入（分叉自 `dd9ba4c`） | 仅 2 个文件：`analyze_seven_sandbox_sampling.py` + `SEVEN_SANDBOX_SAMPLING.md`（对 11 月历史 ZIP 的一次性事后误差复核），无运行时依赖 | **不合入主干**（如需留档，仅保留只读 tag，不进入 `main`） |
| **`origin/archive/research-log-202612`** | `dc93a79` | **已合入 `main`**（`main` 直接父提交） | 完整历史归档，无增量代码 | **无需合并**（保留为只读历史 tag 即可） |
| **`origin/codex/trenv-task-cgroup`** | `b833866` | **已合入 `main`**（零差异） | 早期 TrEnv-X 分支，已合入 | **无需合并，可归档/淘汰** |
| **`origin/feature/trenvx-file-physical-memory`** | `7cb9923` | **已合入 `main`**（零差异） | 早期 TrEnv-X 分支，已合入 | **无需合并，可归档/淘汰** |

### 1.2 `scripts/` 309 个文件冗余分布

| 类别 | 当前数量 | 说明 | 精简后目标 |
| :--- | :---: | :--- | :---: |
| `trenvx_legacy` | 23 | `trenvx*`、`40-`~`46-`、`validate-isolated-trenvx.sh` 等（另含 `backend/trenvx/`） | **0（全部移除）** |
| `exp1_exp2_legacy` | 18 | 早期动机实验 `exp1*`、`exp2*`、`prettier14400*` | **0（全部移除）** |
| `oneoff_study_diag_archive` | 65+ | 11 月 `study/*` 一次性探针、校准、夹具、审计（`provider_*`、`seven_*`、`*_fixture`、`*_probe`、`*_calibration`、`*_diagnostic`、`audit_*`、`smoke_*`、`trace_owned_*.bt` 等） | **0（全部移除）** |
| `monitoring_and_cache_control` | 112 | 其中大量是已废弃的旧监控原型/校准脚本；真正核心的轻测 + 并行 PFN + DAMON 约 20–24 个 | **~22–26（仅留核心）** |
| `workloads_and_schedules` | 53 | 3 SWE + 5 `main` 外部任务 + 合并后的 5 新外部任务（共 13 任务）；清理旧单步诊断/冗余变体 | **~24–28（全量 13 任务）** |
| `platform_infra_and_misc` + `reports` | 38 | 保留核心存储隔离、磁盘守卫、锁频、矩阵汇报与离线自检，清理旧 `v1_closeout` 等一次性脚本 | **~12–16（仅留核心）** |
| **合计** | **309** | **（其中 96 个 `.py` 连 `tests/` 都完全不可达）** | **目标 `<= 75` 个清晰模块（精简 ~75%！）** |

---

## 2. Codex 执行红线

1. **先打保护快照，绝不破坏可逆性**：开工前先在本地创建只读 tag `backup/pre-consolidation-main` 指向当前 `main`（`a25b90a`），确保任意一步均可瞬间回滚。
2. **严禁擅自删除远端分支或 `git push --force`**：Codex 只在本地 `main`（或本地整合分支并 fast-forward 到 `main`）上完成合入、精简与本地清理；远端过时分支的删除命令只整理清单交给人工确认执行。
3. **禁止盲目 `git merge d0987e6`**：因为 `d0987e6` 分叉于 `07f9e6f`（早于 `main` 的 11–12 月大量提交与发布清理），直接 `git merge` 会触发大量冲突并带入 5 万行 SVG。**必须按 Phase 1 的白名单精确提取增量改动并做三方合并！**
4. **每步必过离线测试**：删除每批脚本后立即跑 `bash scripts/check-platform-offline.sh` 与 `python3 -B -m unittest discover -s tests -p 'test_*.py'`，绝不允许留下任何悬空 `import` 或断裂的脚本引用。

---

## Phase 1：择优合入 `origin/feat/agentenv-five-workloads` 到 `main`

### 1.1 创建保护点并核查增量差异

```bash
cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
git tag -f backup/pre-consolidation-main main
# 查看 d0987e6 相对其分叉点 07f9e6f 的完整改动（切勿用 main..d0987e6 直接覆盖 main！）
git diff --stat 07f9e6f..d0987e6
```

### 1.2 精确白名单收拢（仅合入有效资产）

1. **直接检出的全新有效文件（来自 `d0987e6`，共 13 个文件）**：
   - **5 个新 Workload 冻结配置**：
     - `configs/external-apache__logging-log4j2-measured.json`
     - `configs/external-compile-compcert-measured.json`
     - `configs/external-count-dataset-tokens-measured.json`
     - `configs/external-hf-model-inference-measured.json`
     - `configs/external-mozilla__pdf.js-20957-measured.json`
   - **7 个新核心脚本与 C 轻量采集器**：
     - `scripts/guest_meminfo_light.c`（108 行 C 极低开销 Guest 内存采样器）
     - `scripts/external_five.py`
     - `scripts/external_five_oci.py`
     - `scripts/external_endpoint.py`
     - `scripts/check_external_five.py`
     - `scripts/report_external_five.py`
   - **1 个完整离线单元测试**：
     - `tests/test_external_five.py`（298 行）

2. **三方增量合入的既有共享文件（逐文件审阅 `git diff 07f9e6f..d0987e6 -- <file>`，保留 `main` 在 `07f9e6f..a25b90a` 的所有新修复，仅叠加 `d0987e6` 为 5 个新任务引入的兼容扩展）**：
   - `scripts/host_file_monitor.py`
   - `scripts/host_sandbox_monitor.py`
   - `scripts/sandbox_runtime_monitor.py`
   - `scripts/run_external_workload.py`
   - `scripts/run_host_external_workload.py`
   - `scripts/external_workload.py`
   - `scripts/external_guest_proxy.py`
   - `scripts/agentenv_cold_start.py`
   - `scripts/validate_isolated_agentenv.py`
   - `scripts/check-platform-offline.sh`（将 `external_five` 加入离线检查列表）
   - `tests/test_external_workload.py`、`tests/test_prettier_no_proxy.py`

3. **明确禁止合入主干的冗杂物（黑名单）**：
   - `docs/records/evidence/external-five-20261109/**`（~4.5 万行 SVG 与原始大 JSON/log，污染 Git 历史）
   - `scripts/publish_external_five_records.py`（一次性发布脚本）
   - `docs/records/EXTERNAL_FIVE_*.md`（共 7 篇冗长单任务流水账；改为将其中的关键基线数字、镜像来源与预期非零退出码说明浓缩为 1 篇简明文档 `docs/EXTERNAL_WORKLOADS_SUMMARY.md`，体积 `< 15 KiB`）。

### 1.3 Phase 1 验收
```bash
cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
python3 -B -m unittest discover -s tests -p 'test_external_five.py' -v
bash scripts/check-platform-offline.sh
```
全部 PASS 后做一个独立 commit：`feat: cherry-pick five external workloads and C light sampler onto main`。

---

## Phase 2：系统性精简 `scripts/`、`configs/`、`backend/` 与 `patches/`

### 2.1 目标保留核心白名单（Keep-List）

精简后 `evaluation/AgentSandboxBench` 仅围绕 **“AgentENV + IDAX 论文 Evaluation 平台”** 保留五大核心功能集（及其必要的直接传递依赖）：

1. **核心基础设施与安全隔离**：
   - `isolated_storage.py`、`experiment_disk_guard.py`、`storage_supervisor.py`、`storage_lifecycle.py`、`storage_observer.py`
   - `cpu_frequency_lease.py`、`validate_isolated_agentenv.py`、`platform_management.py`、`check-platform-offline.sh`
2. **低开销连续观测 + 亚秒级并行 PFN 去重核心**：
   - 连续轻测：`host_sandbox_monitor.py`、`host_file_monitor.py`、`sandbox_runtime_monitor.py`、`guest_meminfo_light.c`、`guest_memory_collector.py`、`guest_performance.py`、`guest_diskstats.py`、`experiment_memory.py`、`light_memory_round.py`、`run-host-file-monitor.sh`、`run-light-monitor-controls.sh`、`run_light_monitor_controls.py`
   - 并行 PFN 核对与层识别：`host_backing_pfn_batch.py`、`host_backing_pfn_plan.py`、`host_backing_pfn_live.py`、`host_backing_pfns.py`、`host_backing_evidence.py`、`host_backing_charge_scope.py`、`host_file_pfn_query.py`、`host_file_page_charge.py`、`host_rootfs_layers.py`、`host_expanded_files.py`、`host_private_files.py`、`vmm_page_evidence.py`、`paused_process_workers.py`、`ram_page_evidence.py`、`snapshot_cache_residency.py`、`kernel_cache_metadata.py`、`check_mincore_permissions.py`、`host_ublk_info.c`、`vmm_cgroup_launcher.c`、`command_clock.c`
3. **页缓存控制、DAMON 与密度/扩展压测**：
   - `guest_damon_control.py`、`guest_task_damon.py`、`guest_page_cache_control.py`
   - `host_density.py`、`host_scaling.py`、`host_scaling_reference.py`、`host_full_rootfs_control.py`、`host_pressure.py`、`run_density_guests.py`、`run_host_scaling.py`
4. **13 个真实 Workload 适配与多策略调度矩阵**：
   - 3 SWE：`prettier6604_inputs.py`、`prettier6604_boundary.py`、`prettier6604_check.cjs`、`prettier_no_proxy.py`、`light_prettier_rollout.py`、`prepare_prettier6604_rollouts.py`、`run_prettier6604.py`、`run_prettier6604_grpo.py`、`report_prettier6604.py`、`xarray6992_inputs.py`、`xarray6992_boundary.py`、`xarray6992_check.py`、`sphinx7590_inputs.py`、`sphinx7590_boundary.py`、`sphinx7590_check.py`、`prepare_python_schedule_matrix.py`、`run_python_schedule.py`、`run_python_schedule_matrix.py`、`report_python_schedule_matrix.py`
   - 5 原外部任务：`external_workload.py`、`external_oci.py`、`external_guest_proxy.py`、`external_task_metrics.py`、`run_external_workload.py`、`run_host_external_workload.py`、`c4_schedule_inputs.py`、`c4_density_input.py`、`cython_schedule_inputs.py`、`cython_schedule_proxy.py`、`django_schedule_inputs.py`、`django_oci.py`、`matplotlib_schedule_inputs.py`、`text_editing_schedule_inputs.py`、`run_django_schedule_matrix.py`、`run_c4_schedule_matrix.py`、`run_cython_schedule_matrix.py`、`run_matplotlib_schedule_matrix.py`、`run_text_editing_schedule_matrix.py`
   - 5 新外部任务（Phase 1 合入）：`external_five.py`、`external_five_oci.py`、`external_endpoint.py`、`check_external_five.py`、`report_external_five.py`
5. **通用调度辅助与必要支撑模块**：
   - 按 Phase 2.3 的静态可达性脚本核实后，仅保留被上述 1–4 组真实调用的直接支撑模块（如 `host_current_pair.py`、`host_persistent_input.py`、`host_prefix_compare.py`、`host_rollout_shared.py`、`host_schedule_files.py`、`host_schedule_cache_layers.py`、`schedule_smoke_metrics.py`、`task_metrics_prefix.py` 等）。

### 2.2 明确清理清单（Remove-List，分 4 批安全删除）

Codex 严格按以下 4 批顺序清理，**每删完一批立即跑全量离线测试**，出现任何断链当场修复引用而非盲留旧文件：

- **Batch A — 移除全部 TrEnv-X 遗留**：
  - 删除 `backend/trenvx/` 整个目录；
  - 删除 `scripts/*trenv*`、`scripts/40-apply-trenvx-task-cgroup.py`、`scripts/44-smoke-trenvx-service.sh`、`scripts/45-replay-trenvx-exp1.sh`、`scripts/46-run-trenvx-exp1-monitor-pairs.py`；
  - 删除 `configs/trenvx-*.json` 与 `patches/trenvx-*.patch`；
  - 清理保留脚本中对 `trenvx` 的残余分支（若 `use_platform.py` 本身只服务旧 Exp1，一并归入 Batch B 移除）。

- **Batch B — 移除早期 Exp1 / Exp2 遗留**：
  - 删除 `scripts/*exp1*`、`scripts/*exp2*`（共 18 个文件，含 `use_platform.py` / `use-platform.sh` 若仅服务冻结 Exp1 `prettier-14400`；请先核实 `use-platform.sh` 是否仍被其他任务使用，若仅服务 Exp1 则重构为通用入口或删除）；
  - 删除 `configs/exp1-*.json`、`configs/exp2-*.json`、`configs/platform-exp1.json`。

- **Batch C — 移除一次性 `study/*` 诊断、探针、校准、夹具与不可达脚本**：
  - 先编写/运行一次静态依赖扫描（AST `import` + 字符串引用检查 `scripts/*.py` / `*.sh` / `*.c` / `*.cjs`），识别并解除保留模块中对历史审计脚本（如 `verify_initial_acceptance.py`、`audit_*`）的死引用；
  - 删除全部不可达的一次性研究脚本：
    - `provider_*`（含 `patches/agentenv-provider-*.patch`）
    - `seven_*`（`seven_process_repeats.py`、`seven_restored_pages.py`、`run_seven_paused_*.py`）
    - `*_fixture.py`、`*_probe.py`、`*_calibration.py`、`*_diagnostic.py`、`audit_*.py`、`smoke_*.py`
    - `paused_agentenv_boundary.py`、`run_paused_*.py`、`run_fast_export_pause.py`、`run_immediate_image_layers.py`、`run_restore_export_ready.py`、`run_guest_cache_child.py`、`run_guest_cache_two_children.py`、`report_v1_closeout.py`、`report_dynamic_*.py`、`report_two_child_cache.py`、`report_live_child_calibration.py`、`trace_owned_*.bt`、`owned_thread_wait.py`、`collector_fixed_work.c`、`prototype_boundary_memory.py`、`recheck_file_lru.py`、`private_delete_trace.py`、`prewarm_directories.py` 等（**以静态依赖图验证“被保留白名单零引用”为最终删除准绳**）。

- **Batch D — 清理冗余 `configs/`、`patches/` 与 `docs/records/` 碎片**：
  - `configs/`：移除临时/重复变体配置（保留 3 SWE 调度配置、5 原外部配置、5 新外部配置、`source-revisions.json` 及新增的 `kernel-profile.json`）；
  - `docs/records/`：移除 `docs/records/first-frame-opt-20261121/profile_build.py` 等零散历史脚本（仅保留 `tests/` 明确需要的两个轻量离线 JSON 夹具，或将其迁入 `tests/fixtures/`）；
  - `patches/`：移除不再维护的 `trenvx-*.patch`、`agentenv-provider-*.patch`、`incrementaldax-*.patch`（若 `IDAX_sandbox/patches/` 已有权威版本，避免双份陈旧 patch 误导）；仅保留 `agentenv-cache-metadata/`（供可选 B-Diag 内核移植参考）与 `agentenv-v0.1-measurement.patch`（若仍被引用）。

### 2.3 新增仓库卫生自动门禁 `scripts/check_repo_hygiene.py`

新增脚本并接入 `scripts/check-platform-offline.sh`，防止后续迭代再次膨胀：
1. **零断链检查**：对 `scripts/*.py` 与 `tests/test_*.py` 做 AST 语法与本地模块 `import` 完整性检查（不允许出现 `ModuleNotFoundError`）；
2. **文件大小门禁**：禁止任何 `> 1 MiB` 的非代码文件（尤其是 `.svg` / 原始 `.json` / `.log`）进入 Git 跟踪树；
3. **脚本数量与孤立模块告警**：统计 `scripts/` 文件总数（目标 `<= 80`，允许随 M1–M6 适度增至 `<= 100`），并报告未被任何入口或测试引用的孤立脚本；
4. **遗留前缀禁入检查**：确认不再存在 `trenvx`、`exp1_`、`exp2_` 遗留文件。

---

## Phase 3：收拢为单一主干分支并更新文档

### 3.1 `[Codex 可自动执行]` 本地单主干收口与文档同步

1. 确保所有有效改动（Phase 1 + Phase 2）均提交在干净的本地 **`main`** 分支上；
2. 清理本地多余分支（若有），仅保留本地唯一活跃开发分支 `main`（外加只读保护 tag `backup/pre-consolidation-main`）；
3. 更新 `README.md` 与 `docs/COLLABORATOR_GUIDE.md`：
   - 更新平台定位说明（移除 TrEnv-X / Exp1 / Exp2 陈旧描述，列出精简后的 13 个真实任务与核心模块索引）；
   - 在文档索引中指向 `docs/adapt/` 下的三篇执行文档（本计划、[KERNEL_UPGRADE_RUNBOOK.md](./KERNEL_UPGRADE_RUNBOOK.md)、[NEXT_EVALUATION_PLATFORM_PLAN.md](./NEXT_EVALUATION_PLATFORM_PLAN.md)）。
4. 运行最终全量离线验收：
   ```bash
   cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
   python3 scripts/check_repo_hygiene.py
   bash scripts/check-platform-offline.sh
   python3 -B -m unittest discover -s tests -p 'test_*.py'
   ```

### 3.2 `[人工确认执行]` 远端过时分支清理清单

> **Codex 不执行任何 `git push --delete`**，仅在完成 Phase 3.1 后输出下方清单，由仓库管理员确认是否推送并清理远端旧分支：

```bash
# 管理员确认本地 main 验收无误后再手动执行：
cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
# 1. 推送整合后的干净 main
git push origin main

# 2. （可选）先把即将删除的远端分支固化为只读归档 tag，再删除远端分支名，做到零历史丢失 + 分支列表极简：
git tag archive/feat-agentenv-five-workloads-20261110 origin/feat/agentenv-five-workloads
git tag archive/analysis-seven-sandbox-sampling-20261118 origin/analysis/seven-sandbox-sampling
git push origin --tags

# 3. 仅在确认不再需要这些远端分支名时删除（保留唯一主干 origin/main）：
# git push origin --delete \
#   feat/agentenv-five-workloads \
#   analysis/seven-sandbox-sampling \
#   codex/trenv-task-cgroup \
#   feature/trenvx-file-physical-memory \
#   archive/research-log-202612
```

---

## 3. 最终验收标准与衔接说明

| 验收项 | 精简前现状 | 精简与合分支后目标 |
| :--- | :---: | :---: |
| 活跃开发分支数 | 6 条远端分支（有效代码分散在 2 条分支） | **1 条唯一主干 `main`**（历史按需仅存只读 tag） |
| 已适配真实 Agent 任务数 | `main` 仅 8 项（缺 Log4j2 / HF-Inference / PDF.js / TokenCount / CompCert） | **`main` 完整集成 13 项**（直接覆盖论文绝大多数 Tier-1/Tier-2！） |
| `scripts/` 文件数 | 309 个（含 96 个不可达死脚本 + 41 个 TrEnv-X/Exp1/Exp2） | **`<= 80` 个**（净精简 **74%+**，零断链、零遗留） |
| 轻量采集器 | 仅 Python 版 `sandbox_runtime_monitor.py` | 新增 C 版 `guest_meminfo_light.c`（极低扰动） |
| 离线回归与卫生门禁 | 无卫生门禁，未测 `external_five` | `check_repo_hygiene.py` + `check-platform-offline.sh` + `test_external_five.py` **100% PASS** |

> **与 [NEXT_EVALUATION_PLATFORM_PLAN.md](./NEXT_EVALUATION_PLATFORM_PLAN.md) 的衔接提示**：
> 完成本计划后，进入 `NEXT_EVALUATION_PLATFORM_PLAN.md` 的 **Milestone 3** 时，`apache__logging-log4j2`、`hf-model-inference`、`mozilla__pdf.js-20957`、`count-dataset-tokens`、`compile-compcert` 已通过 `external_five.py` 存在于 `main` 中，Codex 只需直接把它们接入统一 `workload_registry.py` 并补充 `train-fasttext` 与 `setup_checkpoint_step`，无需从零重写适配器！
