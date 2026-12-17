# AgentSandboxBench 宿主运行时

[工作负载执行器](../workloads/runner/README.md)调用本目录管理实验机资源。应用选择、采样与回放命令统一见[评测入口](../README.md)。

- [服务生命周期](scripts/evaluation_runtime.py)负责启动、隔离、续租和清理。[磁盘保护](scripts/experiment_disk_guard.py)控制并发写入。
- [镜像缓存](scripts/prepared_image_cache.py)与[驻留检查](scripts/zero_residency.py)校验镜像身份、共享边界和冷启动条件。
- [内存上限](scripts/host_density.py)和[宿主观测](scripts/host_sandbox_monitor.py)提供整组用量与压力计数。页级取证单独解释，见[统计边界](docs/HOST_PHYSICAL_METRICS.md)。

[离线测试](tests/)覆盖当前运行时的主要故障。旧任务注册表、历史调度器、未锁定的服务模板与报表矩阵已移除。构建来源按[常规锁](../../IDAX_sandbox/config/sources.lock.json)或[公平对照锁](../../IDAX_sandbox/config/agentenv-fair.lock.json)核对。`patches/agentenv-cache-metadata` 只供旧诊断格式参考，当前评测不向上游 A 注入该接口。旧执行计划保留原文，[来源记录](docs/adapt/PROVENANCE.md)可供追溯。
