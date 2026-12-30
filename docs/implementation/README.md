# 实现与验证

[当前评测构建](03-build-and-environment.md#当前-idax-评测构建)使用标准 KVM。默认 I 的源码与读回见[共享读取和后台报告](01-codebase-guide.md#默认构建的源码路径)、[空闲块计数](02-interfaces-and-protocols.md#14-空闲小块报告)。下表也覆盖独立 QEMU 原型、常规集成构建与旧版实验。

| 要解决的问题 | 维护位置 |
| --- | --- |
| 对比原生 AgentENV，定位从 guest 到宿主的实现 | [源码地图](01-codebase-guide.md) · [接口与协议](02-interfaces-and-protocols.md) |
| 构建和运行 | [环境与独立构建](03-build-and-environment.md) · [集成手册](../../IDAX_sandbox/docs/runbook.md) · [评测安装](../../evaluation/setup/README.md) |
| 新增实验或排查回归 | [测试与扩展](04-testing-and-verification.md) · [应用评测入口](../../evaluation/README.md) |
| 判断哪些配置仍在生效 | [构建、开关与回退](../../improvements/STATUS.md) · [早期标准 KVM 组合](../../improvements/standard-kvm/results/CURRENT.md) |
| 复核默认版与对照 | [当前评测的核验入口](04-testing-and-verification.md#当前评测的核验入口) · [轨迹与冻结图](../evaluation/trajectories.md) |

[论文主线](../design/08-paper-narrative.md)说明三个机制的设计取舍。[历史资料](../design/README.md#独立研究与历史资料)保留独立原型和早期移植版的实现与实验条件。
