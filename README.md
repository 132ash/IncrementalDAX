# IncrementalDAX

IDAX 在同一宿主机上的沙箱之间共享不可变文件内容。检查点封存已写入的版本，后继按文件偏移读取封存来源，写入保持分支私有。文件页被回收后仍可重新建立共享。

| 目标 | 从这里开始 |
| --- | --- |
| 了解实现 | [源码地图](docs/README.md) · [接口](docs/interfaces.md) · [当前配置](improvements/STATUS.md) |
| 构建与测试 | [独立文件系统](idaxfs/README.md) · [AgentENV 与 Firecracker 集成](IDAX_sandbox/README.md) · [实验安装](evaluation/setup/README.md) |
| 查看命令和分叉 | [六题轨迹与构图](evaluation/workloads/README.md) |
| 核对或重跑实验 | [统一入口](evaluation/README.md) · [三系统 BPO 结果](evaluation/test1-e2e/bpo/README.md) · [验收](evaluation/test1-e2e/bpo/ACCEPTANCE.md) |

在仓库根运行 `evaluation/run.sh check` 检查公开数据，`evaluation/run.sh test` 检查基础流程。两者都无需凭据、虚机或私有回执。

修改前阅读[协作约束](AGENTS.md)和[后续计划](improvements/README.md)。
