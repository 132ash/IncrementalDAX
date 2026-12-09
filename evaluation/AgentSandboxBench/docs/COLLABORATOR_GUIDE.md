# 从离线自检到真实任务

平台面向 AgentENV + IDAX 论文 Evaluation。统一 registry 维护 14 个真实任务，Tier-1 为 8 项；新增控制器支持 OverlayBD/IDAX 五类 MicroVM 后端、连续轻测、Host PFN、六种 rollout 与密度/专项实验。先阅读[M1–M6 交付与使用](adapt/EVALUATION_PLATFORM_STATUS.md)，以下保留原固定实验的兼容入口。

## 离线验收

```bash
bash scripts/check-platform-offline.sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

第一条包含仓库卫生门禁及所有保留的离线测试。用例使用合成输入、临时进程与模拟后端，不启动实验沙箱。门禁对缺失本地导入、静态源码路径、语法、遗留文件名和超过 1 MiB 的已跟踪非代码文件报错；数量及孤立模块如实告警。计划明确保留的文件已有 102 个，任务所有者已确认优先保留核心功能与回归覆盖，接受有依据的数量超标，见[精简验收记录](adapt/CONSOLIDATION_STATUS.md)。

## 原 13 个固定任务的兼容入口

| 任务 | 配置 | 入口 |
|---|---|---|
| Prettier #6604 | [单路径](../configs/platform-prettier6604.json)、[GRPO](../configs/platform-prettier6604-grpo.json)、[BPO](../configs/platform-prettier6604-bpo.json)、[TVcache](../configs/platform-prettier6604-tvcache.json) | `use-platform.sh` / `run_prettier6604_grpo.py` |
| Xarray #6992 | [单路径](../configs/platform-xarray6992.json)、[端点指标](../configs/platform-xarray6992-endpoint-metrics.json) | `use-platform.sh` / `run_python_schedule_matrix.py` |
| Sphinx #7590 | [单路径](../configs/platform-sphinx7590.json)、[端点指标](../configs/platform-sphinx7590-endpoint-metrics.json) | `use-platform.sh` / `run_python_schedule_matrix.py` |
| Django #16819 | [配置](../configs/external-django16819-light.json) | `run_host_external_workload.py` / `run_django_schedule_matrix.py` |
| C4 重分片 | [配置](../configs/external-c4-light.json) | `run_host_external_workload.py` / `run_django_schedule_matrix.py --task c4` |
| Cython 扩展构建 | [配置](../configs/external-cython-light.json) | `run_host_external_workload.py` / `run_django_schedule_matrix.py --task cython` |
| Matplotlib #24177 | [配置](../configs/external-matplotlib24177-light.json) | `run_host_external_workload.py` / `run_django_schedule_matrix.py --task matplotlib24177` |
| 大规模文本编辑 | [配置](../configs/external-text-editing-light.json) | `run_host_external_workload.py` / `run_django_schedule_matrix.py --task text_editing` |
| Log4j2 | [配置](../configs/external-apache__logging-log4j2-measured.json) | `run_host_external_workload.py` |
| HF 模型推理 | [配置](../configs/external-hf-model-inference-measured.json) | 同上 |
| PDF.js #20957 | [配置](../configs/external-mozilla__pdf.js-20957-measured.json) | 同上 |
| 数据集 token 计数 | [配置](../configs/external-count-dataset-tokens-measured.json) | 同上 |
| CompCert 编译 | [配置](../configs/external-compile-compcert-measured.json) | 同上，固定 32 GiB 预算 |

配置不包含镜像或轨迹本身。三个 SWE 的本地输入检查示例：

```bash
bash scripts/use-platform.sh check configs/platform-prettier6604.json --offline
```

两个 Python 任务的七角色边界由 [prepare_python_schedule_matrix.py](../scripts/prepare_python_schedule_matrix.py) 从冻结输入读取。`*-host-current-off.json` 保留为同任务采样关闭对照；`*-light-host.json` 和 `*-shared-files.json` 分别选择连续轻测和共享文件核对，含义不同。

新增五任务先运行 [check_external_five.py](../scripts/check_external_five.py) 的只读输入/宿主预检，提供固定上游结果仓库、任务、配置和已验证 OCI 布局。正式入口的参数为：

```text
python3 scripts/run_host_external_workload.py <config.json> <upstream-directory> --oci-input <verified-oci-directory>
```

镜像来源、历史基线和预期非零退出码见[外部任务摘要](EXTERNAL_WORKLOADS_SUMMARY.md)。原五任务继续支持固定单路径回放；统一 workload registry、通用调度与新增量适配已经接入新的 `evaluation/profile/density/sensitivity/paper` 子命令。本次未重跑全部真实实验。

## 核心模块索引

| 功能 | 主要模块 |
|---|---|
| 统一编排/适配/导出 | `run_evaluation_matrix.py`、`evaluation_runtime.py`、`rollout_engine.py`、`workload_registry.py`、`backend_profiles.py`、`export_paper_artifacts.py` |
| 通用入口与配置 | [use_platform.py](../scripts/use_platform.py)、[platform_tasks.py](../scripts/platform_tasks.py)、[platform_management.py](../scripts/platform_management.py) |
| 隔离、磁盘预算、归属与清理 | [validate_isolated_agentenv.py](../scripts/validate_isolated_agentenv.py)、[isolated_storage.py](../scripts/isolated_storage.py)、`experiment_disk_guard.py`、`storage_{supervisor,lifecycle,observer}.py`、`cpu_frequency_lease.py` |
| 连续轻测 | [host_sandbox_monitor.py](../scripts/host_sandbox_monitor.py)、[host_file_monitor.py](../scripts/host_file_monitor.py)、[sandbox_runtime_monitor.py](../scripts/sandbox_runtime_monitor.py)、[guest_meminfo_light.c](../scripts/guest_meminfo_light.c)、`guest_memory_collector.py` |
| Host backing PFN 与层识别 | [host_backing_pfn_batch.py](../scripts/host_backing_pfn_batch.py)、`host_backing_pfn_{plan,live}.py`、`host_backing_pfns.py`、`host_file_pfn_query.py`、`host_rootfs_layers.py`、`vmm_page_evidence.py` |
| 可选 Guest PFN publication | [paused_process_workers.py](../scripts/paused_process_workers.py)、[pfn_process_io.py](../scripts/pfn_process_io.py)、[host_ram_capture.py](../scripts/host_ram_capture.py)、[host_provider_cache.py](../scripts/host_provider_cache.py) |
| 缓存控制与密度 | `guest_damon_control.py`、`guest_task_damon.py`、`guest_page_cache_control.py`、`host_density.py`、`host_scaling.py`、`host_full_rootfs_control.py` |
| 外部任务与指标 | [external_workload.py](../scripts/external_workload.py)、[external_five.py](../scripts/external_five.py)、[external_task_metrics.py](../scripts/external_task_metrics.py)、`external_five_oci.py`、`external_endpoint.py` |

三个显式保留的组件 `command_clock.c`、`paused_process_workers.py`、`storage_supervisor.py` 目前没有从常规 CLI/test 根到它们的静态调用边，门禁据实报告孤立模块；它们属于计划要求的计时、并行 PFN 与存储保护能力。

## 真实运行与内核边界

真实任务需要固定上游源码、本地镜像、`runtime/bin/aenv`、独立源服务，以及 KVM、Docker、systemd、cgroup v2、挂载和 loop 权限。配置路径属于原实验主机，迁移时须先核对冻结输入与预算。验证动作和预期退出码、补丁、官方测试及资源清理，不能仅以沙箱创建成功判定通过。

[内核 profile](../configs/kernel-profile.json) 记录新的 `6.19.9` Guest/Host 构建结果。Guest B-Core 提供 DAMON，但不提供 `/proc/asb_pagecache`。Guest PFN publication API 还要求诊断 Guest、明确归属的 GET_DATA provider、4096 字节页、BTF/bpftrace/libbpf 和 VMM cgroup；主流程不会自动启用这一能力。普通 Host backing PFN 是独立路径。诊断接口移植参考位于 [patches/agentenv-cache-metadata](../patches/agentenv-cache-metadata)，旧 provider 补丁可从保护 tag 取回。[AgentENV 测量补丁](../patches/agentenv-v0.1-measurement.patch) 保留为固定部署参考，不会在运行时自动应用。

Host 已安装、由操作员重启，并通过 A.4 和新 Host 上的实际 Guest 启动复验：当前运行 `6.19.9-idax-asb-host`，物理机 KVM/IDAX 与所需设备接口可用。A.5 已将新内核设为持久 GRUB 默认；旧 `6.19.9+` 的镜像、initramfs、模块和菜单保留供手动回退。验收证据、三个独立失败服务及安装历史见[本机内核交付记录](adapt/KERNEL_BUILD_STATUS.md)。

测量结果按[宿主物理内存口径](HOST_PHYSICAL_METRICS.md)解释。两份由运行时代码读取的固定文件清单已迁至 [tests/fixtures](../tests/fixtures)，不属于新实验结果。原始日志从归档取回，不把不同运行的读数拼成同一次测量。

## 执行文档与历史

- [仓库整合与精简计划](adapt/REPO_CONSOLIDATION_AND_PRUNING_PLAN.md)
- [内核升级手册](adapt/KERNEL_UPGRADE_RUNBOOK.md)
- [下一阶段 Evaluation 平台计划](adapt/NEXT_EVALUATION_PLATFORM_PLAN.md)
- [本次精简验收、依赖变更与待管理员执行的远端清单](adapt/CONSOLIDATION_STATUS.md)

`backup/pre-consolidation-main` 保留精简前完整主干。远端分支未推送或删除，后续只在本地 `main` 开发。
