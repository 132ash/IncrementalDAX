# IncrementalDAX

**IncrementalDAX 让并行探索的 Agent 分支在独立虚机中复用运行时生成的依赖和构建产物。** 分支可以从不同检查点出发，独立修改、保存和继续分叉。项目关注在固定主机资源下，完成同一张分叉图需要多少时间和内存。

**检查点把私有可写层封为不可变的历史层。** IDAX 让多个子沙箱按块版本找到同一份历史数据，通过只读 DAX 按需共享宿主文件页。修改由各自的 ext4 缓冲，下一次封层后又能被后继共享。版本淘汰时，选择性压实与垃圾回收尽量保留仍在共享的来源。见 [HPDC ’27 论文主线](docs/design/08-paper-narrative.md)和[三个设计挑战](docs/design/08-paper-narrative.md#三个挑战)。

## 当前实验

[当前测试进度](evaluation/test1-e2e/ACCEPTANCE.md) · [实采轨迹和冻结图](evaluation/workloads/trajectories/README.md) · [下一步先用 BPO 选题](evaluation/test1-e2e/NEXT.md)

在仓库根运行 `evaluation/run.sh corpus verify` 即可离线核对 C4、Maven 的六条采样序列和八张冻结图。C4 的四路后继各继续 0–3 次工具，Maven 的六个侧枝各继续 17–37 次。下一步关注长后缀中的同版共读和局部改写。

**新 IDAX 批次默认使用 [standard-kvm-batched-report](evaluation/setup/README.md#idax-默认配置)**（构建 `946901b4`）。共享读取保留 Linux 自动预读，索引交接后向宿主报告客体已释放的小块。未开启读后回收。[C4 四路 BPO 单次对照](evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)峰值 8.056 GiB、整图 174.36 秒，相对 D 分别低 11.23% 和 2.47%。原正式三组仍按登记构建复算。

从 [evaluation/test1-e2e](evaluation/test1-e2e/README.md) 进入。[C4 批次 40N9xYUg](evaluation/test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md)冻结 3/3 图，计时通过 3/9 组。BPO 有三个后继使用同一版约 301 MiB 分片。I 的整组峰值本次比 S 低 13.40%、比 D 低 4.60%，对 D 的整图时延高 0.30%。PaTR 首代 S 的磁盘空间反馈相差 4 KiB，按首差规则停止。见[时序、范围与首差分析](evaluation/test1-e2e/c4/batches/40N9xYUg/ANALYSIS.md)，可用 `evaluation/run.sh e2e verify c4` 复核。

后续按 BPO → PaTR → TVCache 复用同题轨迹。[Codex 根据完整轨迹与逐工具读写设计三图](improvements/current/SAMPLING_DESIGN.md)，C4 显式登记 [`--codex-design`](evaluation/workloads/SAMPLING.md#c4-逐次决定与续采) 后按指定位置续采和核验。三图通过核验后，逐图冷启保留缓存的 TrEnv-X 同栈代理、保存前清缓存的代理和 IDAX 各一次。每题共 9 次无模型整图回放，比较内存、RAM 镜像和耗时。采样与回放均为每台 VM 1 vCPU、4 GiB，每波最多四台。

[构建环境](evaluation/setup/README.md) · [开放式任务设计](improvements/current/SAMPLING_DESIGN.md) · [采样与冻结](evaluation/workloads/SAMPLING.md) · [TVCache 分叉规则](evaluation/workloads/TVCACHE.md) · [系统回放](evaluation/workloads/REPLAY.md)

## 已有实验

以下结果沿用各批原协议。运行 `evaluation/run.sh e2e verify maven` 可离线核对两批 Maven 数据。新批没有逐页诊断，无法从整组峰值差推算消除重复文件页的贡献。

| 批次 | 测量范围与结果 |
| --- | --- |
| [Maven 三策略](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md) | [三张冻结图](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#maven-三策略与多深度前缀树)中，TVCache 用同批八路派生受控树，BPO 和 PaTR 保留实采图。[两轮测量](evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#两轮整图成本)中，IDAX 相对 TrEnv-X 同栈代理少导出 32.2%–48.4% 的 RAM，整组峰值降低 12.4%–17.9%，墙钟未显示一致加速 |
| [Maven 早晚分叉](evaluation/test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md) | 仅 TVCache。由一条真实求解轨迹组合成[八路受控树](evaluation/test1-e2e/maven/batches/nZFxdK9O/rollout/tree.html)。两轮峰值相对保留缓存的同栈代理降低 25.82%–29.06%，相对保存前清缓存的代理降低 10.62%–10.69% |
| [C4 单切点 BPO](evaluation/workloads/SAMPLING.md#单图工程验证) | [两次 S 工程回放](improvements/current/results/ACCEPTANCE.md)每轮核对 28/28 份反馈，其中 4 份按工程规则匹配。只验证可回放性 |
| [受控 GPT 图集](improvements/rollouts/controlled/gpt/README.md) | 8 题 24 图，两轮共 48 对。IDAX 相对同栈代理的峰值内存几何平均下降 14.66%，整图时延下降 4.75%。模板预设部分读写，见 [C4 的训练与验证划分](improvements/rollouts/controlled/gpt/WORKLOADS.md) |

[五系统主实验](evaluation/docs/README.md)仍待完成。旧图集和复算条件见[历史归档](evaluation/archive/README.md)，各阶段验收见[实验索引](improvements/README.md)。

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
