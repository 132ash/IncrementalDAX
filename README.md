# IncrementalDAX

IncrementalDAX 面向有状态 Agent 沙箱。每个分支在独立 VM 中执行，文件修改采用 ext4 buffered write 和私有块写层。保存时封存增量版本。后继可按需映射只读内容，并通过 RAM 快照恢复进程状态。

**当前研究问题**是分叉时能否将普通 page cache 的原页直接交给宿主，供后继共享。默认 C 先写回并主动安装 DAX。实验组 T 还会定向回收旧 RAM 页，B 调整后台写回水位。两者默认关闭。原位接管 D 尚未实现。

- [当前计划](improvements/page-cache-ownership/README.md) · [计划引用的现行位置](improvements/REFERENCES.md) · [优化开关与效果](improvements/STATUS.md)
- [最新验收](improvements/handoff/results/ACCEPTANCE.md) · [Django 和 Ruff 的选择依据](evaluation/workloads/README.md) · [采样和运行](evaluation/README.md)

## 从哪里开始

在仓库根运行 `evaluation/run.sh test`，检查输入、采样保护、保存与后继恢复的关键条件。无需 VM 或模型凭据。仅查看图摘要可用 `evaluation/run.sh check`。修改评测逻辑后按[模块范围](evaluation/README.md)补充检查。

[构建集成环境](IDAX_sandbox/docs/runbook.md)需要 Linux x86_64、KVM、ublk 和锁定工具链。实验构建有单独的[依赖和限制](evaluation/setup/README.md)。还原已发布结果优先从回执复算。

## 仓库分工

| 目录 | 维护内容 |
| --- | --- |
| [improvements](improvements/README.md) | 各阶段计划、专用验证、关键数据、验收及系统优化现状 |
| [evaluation](evaluation/README.md) | 统一工作负载、冻结图、在线采样、离线回放、探针与审计 |
| [IDAX_sandbox](IDAX_sandbox/README.md) | AgentENV 与 Firecracker 集成、构建、宿主和 guest 支持 |
| [idaxfs](idaxfs/README.md) | 文件系统、Linux / QEMU / KVM 补丁和独立机制测试 |
| [docs](docs/README.md) | 设计、接口、构建与技术说明 |
| [moti](moti/README.md) | 独立研究动机实验和固定输入，评测主线使用 evaluation 的冻结图 |

仓库协作与交付约定见 [AGENTS.md](AGENTS.md)。历史论文实验与当前真实应用片段的系统配置和计量范围不同，比较时使用同一批次与同一确认语义。
