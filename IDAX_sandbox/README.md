# IDAX 与 AgentENV 的 Firecracker 实现

[集成原理](docs/architecture.md) · [构建与运行](docs/runbook.md) · [端到端实验安装](../evaluation/setup/README.md)

`src/` 与 `config/` 维护设备、guest helper、存储和构建输入。`scripts/` 负责源码准备和构建。`tests/` 检查生命周期、共享、隔离、压缩和故障清理。

## 常规开发构建

从仓库根目录运行 `bash IDAX_sandbox/scripts/build.sh --flavor all`。按同一份[来源锁](config/sources.lock.json)分别准备上游和集成构建。两套构建各有源码校验、制品哈希和运行配置。评测前核验清单，镜像准备与正式回放分开运行。

| 后端 | 构建路径 | 常规构建配置 |
| --- | --- | --- |
| A · `agentenv-upstream` | `build/upstream` | 上游 AgentENV、OverlayBD、原配 Firecracker 和 6.1.175 guest，缓冲读写，启用 DAMON |
| C · `idax-full` | `build/integrated` | 完整 IDAX、原生基底、6.19.9-idax-asb-guest，直接 I/O、持久化刷新，关闭 DAMON |

两者共用带来源映射补丁的宿主。A 不注册 IDAX 来源。C 默认使用进程内 Rust broker 和合并 native 启动，保留 `IDAX_BROKER_IMPL=python` 与 `IDAX_NATIVE_COMBINED_START=off` 供开发验证。当前公平批次使用单独的[实验安装](../evaluation/setup/README.md)。其中 B 指后台写回水位。


[六题 BPO](../evaluation/test1-e2e/bpo/README.md)使用单独锁定的安装，上游位于 `build/fair/upstream`，S 和 I 共用 `build/standard-kvm-batched-report/integrated`。实际开关以[当前配置](../improvements/STATUS.md)为准。
