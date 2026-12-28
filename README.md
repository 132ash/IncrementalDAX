# IncrementalDAX

**IncrementalDAX 让并行探索的 Agent 分支在独立虚机中复用运行时生成的依赖和构建产物。** 分支可以从不同检查点出发，独立修改、保存和继续分叉。项目关注在固定主机资源下，完成同一张分叉图需要多少时间和内存。

**检查点把私有可写层封为不可变的历史层。** IDAX 让多个子沙箱按块版本找到同一份历史数据，通过只读 DAX 按需共享宿主文件页。修改由各自的 ext4 缓冲，下一次封层后又能被后继共享。版本淘汰时，选择性压实与垃圾回收尽量保留仍在共享的来源。见 [HPDC ’27 论文主线](docs/design/08-paper-narrative.md)和[三个设计挑战](docs/design/08-paper-narrative.md#三个挑战)。

**[HPDC ’27 五系统主实验](evaluation/docs/README.md)** 采用八个任务各三种 EPCC 图，镜像预制，每组独立检查冷态，排除模型等待。每组报告内存、宿主 page cache、工具、检查点保存与恢复、整图时间。TrEnv-X 用同栈仅共享基底的 S 表示。原生 Firecracker + XFS reflink 和 E2B 尚未接入。已完成的配对结果和[逐组时延复核](improvements/latency/results/ACCEPTANCE.md)与该设计分列。

**[GPT 多分支图的两系统复测](improvements/gpt/results/ACCEPTANCE.md)** 基于 EPCC `gpt-6.1-sol` 的八个任务、24 张冻结图。两轮换序的 48 对中，IDAX 相对 TrEnv-X 同栈基础镜像共享代理的峰值内存几何平均下降 14.66%，工具均值下降 5.19%，整图缩短 4.75%。六个数据任务 36 对峰值均下降，几何平均降幅 18.86%。两个代码对照合计下降 0.70%。Maven PaTR 首轮出现秒级停顿。见[采样与复现](evaluation/docs/branching.md)、[逐图结果](improvements/gpt/results/summary.csv)和[逐代工具记录](improvements/gpt/results/patr-tools.csv)。

**[Flash 多分支 EPCC 对照](improvements/branching/results/ACCEPTANCE.md)** 在八个任务上分别采样预设切点的 BPO、八路轨迹离线合并的 TVCache 和按过程分选择的 PaTR。模型根据真实 VM 反馈在指定范围内探索。24 张图、两轮换序共 48 对，IDAX 相对同栈 S 的峰值内存几何平均下降 15.60%。六个数据任务的 36 对均下降，两个代码对照合计上升 0.33%。见[采样与回放](evaluation/docs/branching.md)、[逐图性能](improvements/branching/results/summary.csv)和[长尾记录](improvements/branching/results/patr-tools.csv)。

**[早期 EPCC 八任务实验](improvements/llm/results/ACCEPTANCE.md)** 在六个数据任务和 Django、Xarray 两个代码对照上，分别采样 BPO、TVCache 和多代选择。模型根据真实 VM 反馈选择工具参数，调度器固定分叉结构。相对同栈基础镜像共享，六个数据任务 36 对的峰值几何平均下降 22.64%，工具均值上升 0.74%，整图缩短 3.89%。两个代码对照 12 对的峰值下降 0.13%。见[24 张运行图](evaluation/workloads/README.md#epcc-八任务运行图)、[采样与回放](evaluation/docs/agent.md)和[逐图性能](improvements/llm/results/summary.csv)。

**[受控六任务端到端复测](improvements/readiness/results/ACCEPTANCE.md)** 在同一按需预读构建上比较仅共享基础镜像的 S 和开启增量映射、索引交接与定向归还的 IDAX。六个任务各三种多分支图，两轮反序共 36 对，峰值均降低，配对比值几何平均下降 22.02%。整图和工具均值分别下降 5.01% 与 3.64%，个别发布存在秒级波动。见[任务与图](evaluation/workloads/README.md#运行图)、[制备、回放和复算](evaluation/docs/replay.md)和[逐图结果](improvements/readiness/results/summary.csv)。结果限于本机受控工具流程。

**[早期真实 Agent rollout 单轮初测](improvements/agent-rollout/results/ACCEPTANCE.md)已完成。** 标准 KVM 上，显式选择的 IDAX 组合相对 AgentENV 在五张冻结图中合计用时少 17.03%，内存积分低 50.49%，最大单图峰值从 30.50 降至 27.86 GiB。每图每臂仅跑一次，跳过模型等待，制备另计。两张 Ruff 图贡献了大部分差值，尚不能推断稳定收益或并发容量。见[原计划](improvements/agent-rollout/PLAN.md)和[组合与小图对照](improvements/standard-kvm/results/CURRENT.md)。

- [构建与开关](improvements/STATUS.md) · [工作负载](evaluation/workloads/README.md) · [评测入口](evaluation/README.md) · [历次验收](improvements/README.md)
- [系统设计](docs/design/README.md) · [论文评测与扩展性证据](docs/evaluation/README.md) · [历史机制对照](improvements/standard-kvm/results/EVIDENCE.md#历史选型) · [旧计划引用](improvements/REFERENCES.md)

## 从哪里开始

在仓库根运行 `evaluation/run.sh test`，检查输入、采样保护、保存与后继恢复的关键条件。无需 VM 或模型凭据。仅查看图摘要可用 `evaluation/run.sh check`。修改评测逻辑后按[模块范围](evaluation/README.md)补充检查。

[构建集成环境](IDAX_sandbox/docs/runbook.md)需要 Linux x86_64、KVM、ublk 和锁定工具链。实验构建有单独的[依赖和限制](evaluation/setup/README.md)。还原已发布结果优先从回执复算。

## 仓库分工

| 目录 | 维护内容 |
| --- | --- |
| [improvements](improvements/README.md) | 阶段计划、特定批次的核验与结果、验收及优化现状 |
| [evaluation](evaluation/README.md) | [任务和冻结图](evaluation/workloads/README.md)、采样与回放、[检查点诊断与复算](evaluation/checkpoint/README.md)、构建和宿主观测 |
| [IDAX_sandbox](IDAX_sandbox/README.md) | AgentENV 与 Firecracker 集成、构建、宿主和 guest 支持 |
| [idaxfs](idaxfs/README.md) | 文件系统、Linux / QEMU / KVM 补丁和独立机制测试 |
| [docs](docs/README.md) | 论文主线、设计、源码地图、接口与评测依据 |
| [moti](moti/README.md) | 独立研究动机实验和固定输入，评测主线使用 evaluation 的冻结图 |

仓库协作与交付约定见 [AGENTS.md](AGENTS.md)。历史论文实验与当前真实应用片段的系统配置和计量范围不同，比较时使用同一批次与同一确认语义。
