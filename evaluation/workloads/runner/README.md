# 工作负载执行器

[命令](../../README.md) · [输入和策略](../README.md) · [保存与恢复的诊断](../../checkpoint/README.md)

采样、整图回放和短片段共用 [Engine](engine.py)。本目录承接原 `evaluation/rollout` 的现行代码。旧矩阵和另一套事件回放器已移除。

1. [host](host.py) 选择构建并准备或核验镜像。[run](run.py) 在线时接入[采样策略](../search.py)，回放时载入冻结图，按图中记录的命令、反馈摘要和等待驱动引擎。
2. [runtime](runtime.py) 通过 [AgentSandboxBench](../../AgentSandboxBench/README.md) 管理服务、VM 和快照句柄。[vm](vm/) 负责持久 shell、设备读回、DAX 来源和 RAM 链核验。
3. [decisions](decisions.py) 核对分叉和前缀复用。[metrics](metrics.py) 核对完整事件并提取切点。[audit](audit.py) 在清理前检查策略和回执。计量边界见[复算说明](../../../improvements/handoff/results/MEASUREMENTS.md)。

## 调整 A 的读取与回收策略

[常规配置](backends.py)中 A 的只读下层直接读默认关闭，DAMON 默认开启。[统一入口](../../run.sh) 创建的正式批次设置 `fair=true`，锁定各组的正文直接 I/O 和 DAMON。正式回放不接受旧矩阵的 `--a-direct-io` 或 `--a-damon` 参数。对照时检查实际构建和回执，不能将 A 的 Unsafe 记作断电安全。
