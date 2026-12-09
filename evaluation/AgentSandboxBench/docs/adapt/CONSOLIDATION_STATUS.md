# 仓库精简验收记录

2026-12-09，按 [REPO_CONSOLIDATION_AND_PRUNING_PLAN.md](REPO_CONSOLIDATION_AND_PRUNING_PLAN.md) 执行，精简交付时内核工作完成至 A.3；同日操作员安装并重启后，物理机 A.4 已通过，A.5 已将当前运行的 `6.19.9-idax-asb-host` 设为长期默认，保留旧内核供手动回退。远端未推送、未删除。

## 结果与已确认的数量调整

| 项目 | 精简前 | 当前 |
|---|---:|---:|
| 本地活跃开发分支 | main | main |
| 已接入的真实任务 | 8 | 13 |
| scripts/ 文件数（递归，不含解释器缓存） | 309 | 162 |
| 脚本净减少 | — | 147 / 47.6% |
| 新五任务摘要 | 分支中的大 SVG 与原始日志 | 6371 字节简明摘要 |
| 卫生门禁 | 无 | 导入、静态路径、语法、跟踪资产、遗留名称、数量/孤立模块 |
| 最终完整离线测试 | — | 217 项通过 |

原计划 §2.1 实际列出 **102 个唯一必保留脚本**，仅原始测试直接依赖就将根集合扩大至 114 个，尚未计算传递依赖。任务所有者明确选择“保留核心功能与回归覆盖，接受有依据的数量超标”。因此保留 162 个实际需要或明确要求的文件，未通过迁出目录、兼容壳或改统计口径伪造 ≤80。门禁仍保留 80/100 告警，后续扩大代码面继续可见。

三个静态孤立模块 `command_clock.c`、`paused_process_workers.py`、`storage_supervisor.py` 属于计划显式白名单；保留为独立计时、并行 PFN 与存储监督组件，并在协作者指南标明当前调用状态。它们不是常规任务自动启用的隐藏测量。

## 合入与删除

精简代码提交为 `003583c`；外层仓库的独立 Guest 配置提交为 `8633f5d9`。

保护 tag `backup/pre-consolidation-main` 指向 `a25b90aae5d8ede3b3053bfb9f35274c5afec90e`，完整恢复精简前代码。五任务独立提交为 `143f449`，以 `07f9e6f` 为三方基底叠加 `d0987e6` 白名单；未合入大 SVG、原始 audit 日志和一次性发布脚本。计划文字的“13 个新文件”与实际列举不一致，按列举提取了 5 配置 + 6 源文件 + 1 测试，并另写摘要。

- Batch A：删除 35 个 TrEnv-X 后端、脚本、配置和补丁文件；通用入口保留三个 SWE 的 version 2 配置分发。
- Batch B：删除 21 个 Exp1/Exp2 脚本与配置。仍被真实 SWE 调用的官方判分和快照进程连续性检查提取为 `swe_prettier_oracle.py`、`prettier6604_oracle.py`、`guest-process-continuity.sh`，不保留旧任务默认值。
- Batch C：删除静态闭包外 118 个历史探针、校准、provider/seven runner、旧 whole-cache/paused 报表与一次性入口。删除前先裁断保留控制器中的旧执行模式与源码复制清单；旧参数在资源操作前拒绝。
- Batch D：删除 9 个过时补丁、在线演示配置和历史构建脚本；两份轻量固定清单迁入 `tests/fixtures/`。保留实际使用的 SWE 冻结输入/镜像清单、on/off 对照、轻测与共享文件配置、十个外部配置、source revisions 与 kernel profile。保留配置并非内容重复的同义文件。

每批删除后均运行离线入口与完整 unittest；初次暴露的断链/清理回归修复后重新验收。尤其保留并新增行为测试验证：任务成功或失败均先归档输出、删除凭据、卸载卷再 detach loop；卸载失败不能宣称清理完成或继续 detach；GRPO/BPO 共享文件报告仍调用实际报告器并保留时间口径。没有以删除核心测试换取通过。

## 核心依赖迁移

| 原研究依赖 | 当前核心位置 | 保留的能力 |
|---|---|---|
| `probe_storage_boundary.py` | `isolated_storage.identities` | 只读进程身份/归属，删除写盘配额探针 |
| `prototype_boundary_memory.py` | `guest_memory_collector.py` | 边界 meminfo 协议与采样代码，连续轻测同步导入 |
| `live_task_cache.py` / `seven_*` 调度读取 | `pfn_process_io.py` | 显式调度的 publication 双读、一轮共享读取、PFN 去重与句柄清理 |
| `task_physical_cache.py` / `measure_file_physical.py` | `host_ram_capture.py` | RAM 槽捕获、进程身份、marker 证明 |
| `provider_slot_cache.py` | `host_provider_cache.py` | 明确 owned binding 的 provider 元数据与 PFN 归属 |

三个 PFN helper 合计约 953 行，提取了真实调用所需逻辑，没有把整套旧研究脚本换名保留。删除 BPO Window/GRPO ColdPoints 的旧诊断入口；它们依赖已退役的专用 provider 安装与诊断内核流程。常规调度、DAMON、host-current、shared-files、full-rootfs、density/scaling 及 Host backing PFN 保留。

可选 Guest PFN publication **仍需要** `/proc/asb_pagecache` 诊断 Guest 和有 GET_DATA 元数据的 owned provider；新 `6.19.9` B-Core 不具备该接口。普通 Host backing PFN 路径独立于它。本次没有实现下一阶段 M1–M6，也未声称 13 个真实 workload 已在新内核全量重跑。

下一阶段计划中对 `live_task_cache.py`、`rollout_cache_sessions.py`、`collect_snapshot_child.py` 的旧改造路径，应按本表迁移到实际保留的核心 API；旧实现从保护 tag 查阅。新增五任务已存在，无需重新编写适配器。

## 验证与本机证据

最终命令：

```bash
python3 scripts/check_repo_hygiene.py
bash scripts/check-platform-offline.sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

三项均通过，数量和三个独立组件告警如上；缺失导入、静态源码断链、遗留文件名、超大跟踪资产均为零。测试共 217 项，包括五任务、OCI 与资源归属、PFN publication、清理顺序、普通三策略 check-only、采样与共享文件报告。

本机日志位于 `.artifacts/consolidation/phase1/`、`batch-{a,b,c,d}-{offline,unittest}.log` 和 `final-{hygiene,offline,unittest}.log`。静态依赖图、各批删除清单也在 `.artifacts/consolidation/`，不将原始日志加入 Git。C 轻采集器已静态编译并做真实临时进程的启动、停止、超时验收。

Guest 与 Host 的版本、镜像、SHA256、配置来源、实际 VM 冒烟证据、A.3 操作历史、物理机 A.4 验收及 A.5 长期默认切换见 [KERNEL_BUILD_STATUS.md](KERNEL_BUILD_STATUS.md)。Guest 的独立配置在外层仓库 `IDAX_sandbox/config/guest-asb.config`，原 Guest 配置和构建目录未覆盖。

## 管理员待执行的远端清单

本次仅做本地提交与本地归档 tag。以下命令均未执行；先检查本地主干验收，再由管理员决定是否推送：

```bash
cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
git push origin main
git push origin \
  refs/tags/backup/pre-consolidation-main \
  refs/tags/archive/research-log-202612 \
  refs/tags/archive/feat-agentenv-five-workloads-20261209 \
  refs/tags/archive/analysis-seven-sandbox-sampling-20261209

# 可选：仅在上述历史已远端归档且确认不再需要分支名时，由管理员执行。
# git push origin --delete \
#   feat/agentenv-five-workloads \
#   analysis/seven-sandbox-sampling \
#   codex/trenv-task-cgroup \
#   feature/trenvx-file-physical-memory \
#   archive/research-log-202612
```

不使用 `push --force`。物理机安装、重启、A.4 验收与 A.5 长期默认切换已完成；当前及默认内核为 `6.19.9-idax-asb-host`，旧 `6.19.9+` 保留供手动回退。
