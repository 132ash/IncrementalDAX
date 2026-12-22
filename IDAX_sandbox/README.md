# IDAX 与 AgentENV 的 Firecracker 实现

[构建和宿主配置](docs/runbook.md) · [真实应用评测](../evaluation/README.md) · [当前应用片段验收](../improvements/standard-kvm/results/EVIDENCE.md#保存与交接) · [架构说明](docs/architecture.md)

从仓库根目录运行 `bash IDAX_sandbox/scripts/build.sh --flavor all`。按同一份[来源锁](config/sources.lock.json)分别准备上游和集成构建。两套构建各有源码校验、制品哈希和运行配置。评测前核验清单，镜像准备与正式回放分开运行。

| 后端 | 构建路径 | 常规构建配置 |
| --- | --- | --- |
| A · `agentenv-upstream` | `build/upstream` | 上游 AgentENV、OverlayBD、原配 Firecracker 和 6.1.175 guest，缓冲读写，启用 DAMON |
| C · `idax-full` | `build/integrated` | 完整 IDAX、原生基底、6.19.9-idax-asb-guest，直接 I/O、持久化刷新，关闭 DAMON |

两者共用带来源映射补丁的宿主。A 不注册 IDAX 来源。C 默认使用进程内 Rust broker 和合并 native 启动，保留 `IDAX_BROKER_IMPL=python` 与 `IDAX_NATIVE_COMBINED_START=off` 供开发验证。当前公平批次使用单独的[实验安装](../evaluation/setup/README.md)。其中 B 指后台写回水位。

## 代码与证据

| 路径 | 用途 |
| --- | --- |
| [src/](src/) · [config/](config/) | Firecracker 设备、guest helper、存储、AgentENV 集成和构建输入 |
| [scripts/](scripts/) · [tests/](tests/) | 源码准备、构建、运行配置、嵌套测试与回归 |
| [改进记录](../improvements/README.md) | 仍在使用的优化、验证位置和历史查阅方式 |
| [历史结果](results/README.md) · [M1 报告](docs/M1-report.md) | 早期嵌套宿主上的移植验收和同栈对照 |

`vendor/`、`build/`、`runtime/` 和原始 runs 在本机生成。通过 `build/integrated/patches/` 可复查集成差异。`--mode` 入口服务于早期同栈开发，当前评测用 `--backend` 和[统一入口](../evaluation/run.sh)。
