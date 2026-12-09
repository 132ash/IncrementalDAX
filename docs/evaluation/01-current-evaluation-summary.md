# 01. 当前实验方法总结与差距审计（Current Evaluation Summary & Gap Audit）

> **本文定位**：系统盘点 IncrementalDAX 项目迄今在 **`moti/`（动机实验）**、**`idaxfs/`（独立 QEMU/KVM 文件系统原型）** 与 **`IDAX_sandbox/`（AgentENV + Firecracker 生产沙箱集成）** 三个阶段所采用的实验方法、工作负载、Rollout 模式、基线配置与计量体系，并对照 FAST / OSDI / SOSP 顶会论文标准进行严格的**覆盖度与差距审计**，作为制定完整 Evaluation 方案的出发点。

---

## 1. 当前三阶段实验全景总览

项目已经构建了一套较为严谨的受控实验基础设施，跨越三个演进阶段：

| 阶段 / 目录 | 实验平台与架构 | 核心实验编号 | 对比基线 | 工作负载与 Rollout 规模 | 主要回答的问题 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **阶段 1：动机验证**<br/>[`moti/`](../../moti/README.md) | 物理机直接部署<br/>AgentENV vs TrEnv-X<br/>(`2 vCPU / 4 GiB`) | **Exp1**（单应用冷启）<br/>**Exp2**（4 轮 C/R）<br/>**Exp3**（7 分支 RL 分叉） | AgentENV (`preserve` / `drop`, `ioEngine=0/2`) vs TrEnv-X (静态 DAX + 离线打包上界) | Prettier `#14400` / `#6604`、Xarray `#6992`、Sphinx `#7590`<br/>GRPO / BPO / TVCache（7 轨迹） | 量化跨 VM 页缓存冗余（56%–73%）、清缓存延迟雪崩（+82.3%）及静态 DAX 离线打包瓶颈（~3 s 且丢进程态） |
| **阶段 2：独立文件系统原型**<br/>[`idaxfs/`](../../idaxfs/README.md) | 两层嵌套 KVM<br/>L1 `24 vCPU / 24 GiB` (`2.8 GHz`)<br/>L2 QEMU `8.2.2` (`2 vCPU / 3 GiB`) | **18 场景全矩阵**<br/>**Round 1–3 Canary**<br/>**K1 / K2 / K3 微基准**<br/>**10 崩溃边界 + KASAN/KCSAN** | 同栈 QEMU + OverlayBD (`O_DIRECT`, durable `FLUSH`) | 3 仓库（Xarray/Sphinx/Prettier）× 3 策略（GRPO/BPO/TVCache）× 4/7 轨迹 + 合成 K1–K3 | 验证核心文件系统机制跨策略通用性、微基准独立收益（游标 19.3×、元数据 −98.75%、32 代 BlockGC）与崩溃一致性 |
| **阶段 3：生产沙箱集成**<br/>[`IDAX_sandbox/`](../../IDAX_sandbox/README.md) | 两层嵌套 KVM<br/>L1 `16 vCPU / 24 GiB` (`2.0 GHz`)<br/>L2 Firecracker `1.15.1` (`2 vCPU / 2 GiB`) | **E1–E4**（论文主评估 40 组）<br/>**M1.5**（Fork 路径优化）<br/>**F1–F4**（`fork_compact` 闭环）<br/>**B1–B3 / B1-vsock**（`rust_broker`）<br/>**P0–P4 / C1–C3**（正确性铁证） | 同栈 Firecracker + OverlayBD (`O_DIRECT`, durable `FLUSH`) + 内部消融变体（`zeroed-off` / `handoff-off` / `full-suffix` / `python broker`） | 3 仓库（4 并发 7 分支主图 + 独立 `late`）+ E2 (`N=1/4/7`) + E3/F2/F3/F4 合成多代链 + 4k 小文件密度对照 | 验证 AgentENV 零 API 变更集成下的端到端内存/快照/分叉收益、选择性合并与 GC 收敛、以及进程内 Rust Broker 工程收口 |

---

## 2. 现有实验方法的五大核心组成部分

### 2.1 现有工作负载（Workloads）
当前全部真实端到端实验均围绕 **3 个冻结的 DeepSeek 交互式代码修复轨迹** 展开（源自 SWE-bench / SWE-PolyBench，运行期不调用在线 LLM API，保留原始探索失败与预期失败测试）：

| 任务 | 来源与生态 | 命令规模（7 轨迹） | 文件系统特征 | 分支拓扑结构 |
| :--- | :--- | :---: | :--- | :--- |
| **`pydata__xarray-6992`** | SWE-bench · Python / pytest | BPO 104 / GRPO 230 | 大型科学计算 Python 依赖树（NumPy/Pandas），文件缓存最大 | 1 主干（5 段）+ `S1` 分 3 `early` + `S2` 分 3 `late`（立即分歧） |
| **`sphinx-doc__sphinx-7590`** | SWE-bench · Python / pytest | BPO 104 / GRPO 230 | 密集小 Python 源码文件读取 + C++ domain 解析 | 同上（立即分歧） |
| **`prettier__prettier-6604`** | SWE-PolyBench · Node.js / Jest | BPO 84 / GRPO 189 | 海量 `node_modules` 散碎文件 + 高匿名 V8 堆内存 | 同上；3 `early` 共享 `early_inspect`、3 `late` 共享 `late_inspect` |

此外，在机制验证中辅以 4 类轻量合成微基准：
- **K1（活跃游标）**：10,000 历史文件 + 100 新增待交接文件；
- **K2（双窗口元数据）**：7 台 VM 分散读取/映射大量小文件；
- **K3 / E3 / F2 / F3 / F4（多代覆写与合并）**：每代覆写 `16 MiB` 热点 + `16 MiB` 交替槽 + `16 KiB` 合法小残余（6–12 代真实 VM，300 代存储层压测）；
- **`handoff_workloads.py`（文件密度）**：`4,096 × 4 KiB` 小文件、大文件、混合尺寸与覆写。

### 2.2 现有 Rollout 调度方式
- **`idaxfs/` 18 场景矩阵**（[`rl_rollout.py`](../../idaxfs/performance/scripts/rl_rollout.py)）：
  - **GRPO**：7（或 4）个独立 VM 并发冷启动并完整重跑整条路径（0 保存、0 恢复）；
  - **BPO**：主干顺序执行并在固定切点 `S1`、`S2` 保存 2 次快照，随后并行恢复全部 6（或 3）个子分支；
  - **并发 TVCache**：按静态冻结的 7 轨迹计算最长公共前缀树，沿树递归并发推进（仅 Prettier 因共享 inspect 段少跑 4 段、保存 4 次）。
- **`IDAX_sandbox/` E1 / F1 / B1 主图**（[`common.py`](../../IDAX_sandbox/scripts/paper_eval/common.py)）：
  - 采用固定 4 并发两阶段波次图：`backbone` 前 2 段 → `early fork` 派生 3 子（4 VM 并发）→ early 结束并回收 3 子 → `repository snapshot` → `late fork` 派生 3 子（4 VM 并发）→ 核验全部 7 条分支补丁；
  - 另增 `independent late`（取消 `late fork` 前的 `repository snapshot`）与 E2（同构 `N=1/4/7` 主干复制并发）。

### 2.3 现有 Baseline 选择
- **主对比基线**：几乎全部实验均只与 **同栈 OverlayBD（`O_DIRECT` + durable `FLUSH`，保留自然页缓存，关闭 pool/DAMON/KSM）** 单一外部基线对比。
- **内部机制消融基线**：`zeroed-off`、`handoff-off`、`GC-off / GC-only`、`full-suffix compaction`、`M1.5 开关关闭`、`Python broker`、`VSOCK legacy 重连`、`16 MiB 同步预填`。
- **仅在动机阶段出现、未进入正式主评的基线**：`AgentENV drop_caches`（仅 Exp2）、`TrEnv-X`（仅 Exp1–Exp3）。

### 2.4 现有受控变量与公平性协议（值得保留的核心优势）
当前实验基础设施在**公平性与可信度**方面建立了极高标准，后续扩展应全面继承：
1. **严格同栈隔离**：L0 物理机锁频（`2.0 GHz` / `2.8 GHz`）+ 关 KSM → L1 专用带补丁 KVM 宿主机 → L2 被测 VM；双侧共用同一 `Linux 6.19.9` Guest 内核与完全相同的 `tools` 构建版本；
2. **对称持久化语义**：正文统一强制 `O_DIRECT`（逐阶段校验 `/proc/<pid>/fdinfo` flags）与 durable `FLUSH`/`FUA`；
3. **抗漂移交替顺序**：每轮清空 L1 页缓存，按严格串行交替反序（`O→I / I→O / O→I`）执行；汇报中位数与 `[min, max]`，失败预跑整批剔除归档而不挑样本；
4. **严格正确性与零残留门禁**：比对所有分支 `git diff --binary` 补丁、完整命令退出码与 pytest/Jest 计数；核验进程、`ublk`、来源 FD 与 cgroup 零残留。

### 2.5 现有四维指标口径（值得保留的核心优势）
- **四维互补内存计量**（杜绝 RSS 虚报）：① 宿主总物理内存 **Host PFN 并集**（`mincore` + `pagemap` 去重，不触冷页）；② **文件缓存物理 PFN 并集**（Guest `/proc/kpageflags`+`/proc/kcore` 映射至 Host PFN）；③ 连续内核记账峰值 **`cgroup v2 memory.peak`**；④ `50 ms` 采样梯形积分 **`GiB·s`**。
- **细粒度生命周期分解**：`start`、`snapshot`（拆出 `pause` / `freeze` / `seal` / `handoff` / `save` / `GC`）、`fork`（多子全部就绪墙钟）、工具累计墙钟与 Guest `RUSAGE_CHILDREN` CPU。
- **逐页共享铁证**：`mmap` 逐页校验 **`文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN`** 四元组全链路一致。

---

## 3. 面向顶会（FAST / OSDI / SOSP）的六大现状差距审计

结合 [`coverage_checklist.csv`](../../IDAX_sandbox/results/paper-eval/coverage_checklist.csv) 与顶会审稿视角，当前实验距离“无懈可击的完整论文 Evaluation”存在 **六大核心缺口**：

### 缺口 1：Workload 覆盖面过窄，且未能充分打穿“增量封层”的核心卖点
- **问题现状**：全部端到端实验仅使用 **3 个 SWE 代码修复任务**（且其中 2 个均为 Python pytest 仓库），全部属于“基础镜像已预装所有依赖、运行期仅读源码并修改几十行代码”的静态只读主导型负载。
- **审稿风险**：
  1. **泛化性质疑**：审稿人会质疑结论是否只适用于小型 Python/JS 代码修复，无法代表数据处理、ML 训练/推理、C++/JVM 环境构建、大文件编辑等真实 Agent 沙箱负载；
  2. **核心卖点区分度不足**：由于 SWE 任务的运行期新写入量很小（往往只有几 KB 补丁和少量 `__pycache__`），在真实任务上 **IDAX（增量封层 DAX）相对于 Static-DAX（仅共享基础镜像）的额外收益被严重低估**，只能靠 E4/F2 的人工 `32 MiB` 热点文件来证明增量共享价值！
  3. 急需引入 [`workload.md`](./workload.md) 中调研的**运行期下载数据/模型权重、安装依赖/JDK、编译大工程、处理百万行大文件/千文件分片**类真实任务。

### 缺口 2：Baseline 维度单一，缺少对抗性替代方案的正面实测
- **问题现状**：`IDAX_sandbox` 论文评估几乎只跑了 `OverlayBD (Preserve Cache)` 单一外部基线，且显式关闭了 KSM、DAMON 与 Balloon 回收，也缺少与“静态基础层 DAX”的同栈直接对比。
- **审稿风险**（对应 [`05-paper-writing-blueprint.md`](../vs-agentenv/05-paper-writing-blueprint.md) 中的高频拷问）：
  1. *“为什么不开宿主机 **KSM** 去重？”* —— 目前只有定性辩护，没有实测数据量化 KSM 在短生命周期 rollout 中的收敛慢、CPU 开销与 CoW 抖动；
  2. *“AgentENV 生产环境默认用 **DAMON Reclaim + Balloon** 回收空闲页缓存（官方宣称高超卖），为什么你们把 DAMON 关了？开了 DAMON 后 IDAX 还有优势吗？”* —— 必须正面实测 `OverlayBD + DAMON/Drop`，证明其内存与执行延迟的剪刀差；
  3. *“你们比 **只共享基础层的 Static-DAX（TrEnv-X 思路）** 到底在真实任务上多省了多少？”* —— 必须在运行期产生新热层的任务上提供同栈 `Static-DAX` 基线对比；
  4. *“如果采用 **RAM 快照 CoW**（不剥离文件缓存）或 **VirtioFS** 呢？”* —— 需形成完整正交的基线矩阵。

### 缺口 3：Rollout 方式不够完整且真实性不足
- **问题现状**：
  - `IDAX_sandbox` 仅评估了一种固定 4 并发两段式波次图（`early 3 → 回收 → snapshot → late 3`），尚未在生产沙箱栈上系统评估 GRPO、在线 TVCache、深层 MCTS/Beam Search 与多任务混部；
  - 现有的 `BPO` 切点是人工指定的两段边界，现有的 `TVCache` 仅是静态轨迹前缀树回放，没有模拟真实线上动态到达、缓存驱逐与异步 fork；
  - 全部回放均是**零思考时间（Zero Think-Time）背靠背连续执行**，而真实 Agent RL rollout 中每步工具调用之间存在数秒至十余秒的 LLM 推理等待（Think Time）。
- **审稿风险**：无 Think Time 会严重失真地评估① 沙箱在内存中的真实驻留时间积分（`GiB·s`）、② KSM/DAMON 在思考空档期的工作效果、③ 真实高并发下的单机密度与 rollout 吞吐（trajectories/min）。

### 缺口 4：缺少“单机内存饱和密度（Saturation Density）”与集群级吞吐实测
- **问题现状**：[`coverage_checklist.csv`](../../IDAX_sandbox/results/paper-eval/coverage_checklist.csv) 已明确标注 `EQ2: 实测最大单机沙箱密度 — 未测`（当前 E2 只测到 `N=7`，远未触顶 `24 GiB` L1 内存墙）。
- **审稿风险**：论文核心卖点是“降低内存开销以提升单机 RL 并发密度”，如果没有在**固定内存预算（Memory Cap）**下测出 OOM-free 最大并发沙箱数及对应的 rollout 吞吐提升倍数，故事的“最后一公里”就不够震撼。

### 缺口 5：缺少系统化的参数敏感性分析（Sensitivity Analysis）与性能隔离评估
- **问题现状**：对照 **RASK (FAST '26)** 和 **AgileLog (SOSP '26)**：
  - RASK 对内部关键阈值（如 merge/split 阈值、负载读写比、局部性偏斜度）做了完整的敏感性扫描；而 IDAX 的核心设计参数（`short_read_threshold = 512 KiB`、`mmap_window = 1 GiB`、`min_liveness = 0.30`、`min_reclaim_bytes = 32 MiB`、`max_sources = 24`、`prefault_budget = 128 KiB`）大多只验证了单一经验值，缺少参数扫描曲线；
  - AgileLog 强调多分支之间的**性能隔离（Performance Isolation）**（一个重负载/异常子沙箱是否干扰兄弟沙箱尾延迟），目前 IDAX 仅验证了功能写隔离，尚未量化高并发写/读混合时的兄弟性能干扰。

### 缺口 6：评估环境依赖嵌套虚拟化与小轮次样本，真实任务上的多代演化仍靠合成脚本
- **问题现状**：
  - 当前全部实测都在 24 GiB 嵌套 L1 VM 内运行（受限于 L1 内存上限与嵌套 KVM EPT 叠加开销），且 F1/B1/E2–E4 仅跑 2 轮，个别单轮出现 RAM/时延波动；
  - 多代演化（E3 / F2 / F3 / F4）目前全部基于人工合成的 `16 MiB` 覆写脚本，尚未在**真实多轮 Agent 轨迹**（如 10+ 步迭代调试、MCTS 搜索或 `caffe-cifar-10` 构建训练）上展现多代封层与选择性 Compaction 的端到端表现。

---

> **下一步阅读**：[02. 完整 Evaluation 指导手册](./02-evaluation-guide.md)（针对上述六大缺口，结合 TVCache / DeltaBox / AgileLog / RASK 范式与 [`workload.md`](./workload.md) 给出完整可执行的论文级评估蓝图）
