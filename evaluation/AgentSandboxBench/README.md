# AgentSandboxBench 宿主运行时

[工作负载执行器](../workloads/runner/README.md)调用本目录管理实验机资源。应用选择、采样与回放命令统一见[评测入口](../README.md)。

- [服务生命周期](scripts/evaluation_runtime.py)负责启动、隔离、续租和清理。[磁盘保护](scripts/experiment_disk_guard.py)控制并发写入。
- [镜像缓存](scripts/prepared_image_cache.py)与[驻留检查](scripts/zero_residency.py)校验镜像身份、共享边界和冷启动条件。
- [内存上限](scripts/host_density.py)和[宿主观测](scripts/host_sandbox_monitor.py)提供整组用量与压力计数。页级取证单独解释，见[统计边界](docs/HOST_PHYSICAL_METRICS.md)。

[离线测试](tests/)覆盖镜像制备、服务退出、内存限制和采样隔离。上游许可见 [AgentENV](third_party/AgentENV.LICENSE)。
