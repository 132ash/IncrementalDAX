# IncrementalDAX

IncrementalDAX 让独立虚机共享 Agent 运行中生成的依赖、构建产物和其他文件数据。**ext4 负责缓冲写，OverlayBD 在检查点封存私有增量，增量 DAX 让后继按需映射其中的只读文件页。** 同一份块版本既能恢复磁盘，也能在文件缓存被淘汰后重新建立共享。进程和设备状态随 VM 快照恢复。

**[候选论文主线](docs/design/09-late-block-binding.md)** 追问，ext4 写入一页数据后，能否等到分配盘块时才让 OverlayBD 绑定这份数据，后继再从原处直接读取？该方案尚未实现。[现有架构与实测证据](docs/design/08-paper-narrative.md)支持从块快照重建共享，尚未证明相对 Shale 的端到端优势。

- [整图对照与共享证据](improvements/evidence/README.md) · [默认路径与实验开关](improvements/STATUS.md) · [Django 和 Ruff 的选择依据](evaluation/workloads/README.md) · [采样和运行](evaluation/README.md)
- [阶段计划与验收](improvements/README.md) · [写回与交接](improvements/handoff/results/ACCEPTANCE.md) · [文件生命周期](improvements/file-lifecycle/results/ACCEPTANCE.md) · [版本回收](improvements/version-reclamation/results/ACCEPTANCE.md) · [计划引用的现行位置](improvements/REFERENCES.md)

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
