# IncrementalDAX

**IncrementalDAX 让并行探索的 Agent 分支在独立虚机中复用运行时生成的依赖和构建产物。** 分支可以从不同检查点出发，独立修改、保存和继续分叉。项目关注在固定主机资源下，完成同一张分叉图需要多少时间和内存。

**检查点把私有可写层封为不可变的历史层。** IDAX 让多个子沙箱按块版本找到同一份历史数据，通过只读 DAX 按需共享宿主文件页。修改由各自的 ext4 缓冲，下一次封层后又能被后继共享。版本淘汰时，选择性压实与垃圾回收尽量保留仍在共享的来源。见 [HPDC ’27 论文主线](docs/design/08-paper-narrative.md)和[三个设计挑战](docs/design/08-paper-narrative.md#三个挑战)。

**[当前测试方式、工作负载与结果](improvements/current/README.md)** 汇总 EPCC GPT 采样的 8 个任务和 24 张执行图。两轮换序共 48 对，IDAX 相对仅共享基础镜像的同栈 TrEnv-X 代理，峰值内存几何平均下降 14.66%，整图时延下降 4.75%。六个数据任务的峰值全部下降，两个代码对照收益有限。任务模板预设了部分读写行为，见 [C4 的训练与验证划分](improvements/current/WORKLOADS.md)。

[开放式任务](improvements/current/ADJUSTMENTS.md#epcc-采样与离线构图)使用 EPCC `deepseek-v4-flash`，开启思考，推理强度 `high`，不设 token 或轨迹预算。[采样入口](improvements/rollouts/TASKS.md#采样入口与范围)已通过最小真实探测，完整轨迹 0/24。见[进度与卡点](improvements/current/PROGRESS.md)。

[五系统主实验](evaluation/docs/README.md)仍待完成。上述结果只含两个系统，其他批次的独立对照与历史验收见[实验索引](improvements/README.md)。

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
