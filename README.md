# IncrementalDAX

**IncrementalDAX 让并行探索的 Agent 分支在独立虚机中复用运行时生成的依赖和构建产物。** 分支可以从不同检查点出发，独立修改、保存和继续分叉。项目关注在固定主机资源下，完成同一张分叉图需要多少时间和内存。

**检查点把私有可写层封为不可变的历史层。** IDAX 让多个子沙箱按块版本找到同一份历史数据，通过只读 DAX 按需共享宿主文件页。修改由各自的 ext4 缓冲，下一次封层后又能被后继共享。版本淘汰时，选择性压实与垃圾回收尽量保留仍在共享的来源。见 [HPDC ’27 论文主线](docs/design/08-paper-narrative.md)和[三个设计挑战](docs/design/08-paper-narrative.md#三个挑战)。

**当前实验从 [evaluation/test1-e2e](evaluation/test1-e2e/README.md) 进入。** Maven 的三策略实例包含[实采数据与归因](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)、[构建与采样](evaluation/setup/README.md)和[下一步](evaluation/test1-e2e/NEXT.md)。运行 `evaluation/run.sh e2e verify` 可离线核对仓内结果。先前的图集、复算工具和使用条件见[历史归档](evaluation/archive/README.md)。

[Maven 早晚分叉实验](evaluation/test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)单独比较 TVCache。将一条实采求解轨迹组合成[八路受控树](evaluation/test1-e2e/maven/batches/nZFxdK9O/rollout/tree.html)，在第 4、19–20、28–30 步分叉。两轮换序中，IDAX 整组峰值相对保留缓存的 TrEnv-X 同栈代理降低 25.82%–29.06%，相对保存前清缓存的代理降低 10.62%–10.69%。后续任务按[早晚分叉规则](evaluation/workloads/TVCACHE.md)分别核验结构和实际工作。

**[受控 GPT 的测试方式、工作负载与结果](improvements/rollouts/controlled/gpt/README.md)** 汇总 EPCC GPT 采样的 8 个任务和 24 张执行图。两轮换序共 48 对，IDAX 相对仅共享基础镜像的同栈 TrEnv-X 代理，峰值内存几何平均下降 14.66%，整图时延下降 4.75%。六个数据任务的峰值全部下降，两个代码对照收益有限。任务模板预设了部分读写行为，见 [C4 的训练与验证划分](improvements/rollouts/controlled/gpt/WORKLOADS.md)。

[开放式任务](improvements/current/SAMPLING_DESIGN.md)让 EPCC Flash 在独立 VM 内解题，按实际操作和反馈构图。三策略的新采样使用原生工具调用。[C4 单切点 BPO](evaluation/workloads/SAMPLING.md#单图工程验证)在两路独立修复后完成交付，工程图在 S 上[两次无模型回放](improvements/current/results/ACCEPTANCE.md)每轮核对 28/28 份反馈，其中 4 份按工程规则匹配。Maven 已[冻结三张完整图](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#maven-三策略与多深度前缀树)。TVCache 使用同批八路另建受控树，在第 1、2、3 条工具后分叉。BPO 和 PaTR 保持原样。[三图两轮实测](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#两轮整图成本)中，IDAX 相对 TrEnv-X 同栈代理的新增 RAM 镜像减少 32.2% 至 48.4%，整组峰值下降 12.4% 至 17.9%。回放采用另行记录的反馈核验规则，墙钟未显示一致加速。

[五系统主实验](evaluation/docs/README.md)仍待完成。上述结果只含两个系统，其他批次的独立对照与历史验收见[实验索引](improvements/README.md)。

- [构建与开关](improvements/STATUS.md) · [工作负载](evaluation/workloads/README.md) · [评测入口](evaluation/README.md) · [历次验收](improvements/README.md)
- [系统设计](docs/design/README.md) · [论文评测与扩展性证据](docs/evaluation/README.md) · [历史机制对照](improvements/standard-kvm/results/EVIDENCE.md#历史选型) · [旧计划引用](improvements/REFERENCES.md)

## 从哪里开始

在仓库根运行 `evaluation/run.sh test`，快速检查采样、分支合并及快照释放。无需 VM 或模型凭据。仅查看图摘要可用 `evaluation/run.sh check`。修改评测逻辑后按[模块范围](evaluation/README.md)补充检查。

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
