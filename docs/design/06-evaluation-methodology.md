# 第 6 章：实验设计（Evaluation Methodology）

> 当前应用实验见[任务采样与回放](../../evaluation/README.md)和[当前应用片段验收](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。本篇所述同栈 Firecracker 与独立文件系统实验沿用各自的历史条件。 下文的主要内存指标是 PFN 并集，四路测量采用 cgroup 峰值和积分。

---

## 6.1 核心评估问题（Evaluation Questions）

参照 FAST / OSDI 论文的评估结构，实验设计旨在回答五个层层递进的问题：

| 评估问题 | 对应实验组 | 核心验证目标 |
| :--- | :--- | :--- |
| **EQ1：端到端收益是否跨仓库、跨策略稳定成立？** | Firecracker **E1** + **`fork_compact` F1** + **`rust_broker` B1 / B1-vsock**（3 仓库 + 独立 `late fork`）<br/>+ 独立 `idaxfs` **18 场景矩阵 & Round 3 Canary** | 证明内存节省、快照/恢复收益与低 CPU 代价在科学计算 Python、密集小文件 Python、Node/TS 生态及 GRPO/BPO/TVCache 策略下均成立，并检验 `early/late fork` 与进程内 Rust Broker 收口后的端到端收益。 |
| **EQ2：并发沙箱数增加时，物理内存如何扩展？** | Firecracker **E2**（`N = 1 / 4 / 7` 同构主干） | 量化随并发度提升的总 PFN 并集、文件缓存并集、`cgroup memory.peak` 与边际物理内存增量（`ΔPFN / ΔVM`）。 |
| **EQ3：多代演化、小残余钉死、空间收敛与共享权衡？** | Firecracker **E3**（6 代）+ **`fork_compact` F2 / F3 / F4**（12 代活链收敛、Selective vs Full-Suffix、预算 4 与 300 代链）<br/>+ 独立 `idaxfs` **K3**（32 代覆写 + `BlockGC`） | 检验首代至末代新增热点页的 100% 宿主 PFN 共享、每代封层耗时、有界 `NativeBlockGC`、破解小残余钉死的 DAX 感知选择性 Compaction 收敛效果及突破 256 槽位边界。 |
| **EQ4：每项关键机制各自贡献了多少收益与代价？** | Firecracker **E4** + **M1.5** + **`fork_compact` Phase 1 & 密度对照** + **`rust_broker` B2 & VSOCK 对照**<br/>+ 独立 `idaxfs` **K1 / K2 / Round 1–3** 消融 | 拆解显式 ZERO、增量交接、VSOCK 缓冲批写、进程内 Rust Broker 与合并启动、VSOCK 共享截止时间预算、紧凑 mmap 窗口、短期 read 窗口与当前集合游标的独立贡献。 |
| **EQ5：正确性、写隔离与崩溃恢复是否零妥协？** | Firecracker **P0–P4** + **`p3_compact`（C1–C3 + 37 项存储/GC/Broker 单测）** + **`p2/p3` 审计**<br/>+ 独立 `idaxfs`（10 提交中断边界 + KASAN/KCSAN + 终态逐字节一致） | 从逐页 `文件偏移→GPA→HVA→Host PFN` 铁证、真实 `vmsplice` GUP pin 保守保留、Compaction 故障边界、`server` 进程 `native_server_fds() == 0` 零泄漏到真实工具补丁逐字节比对，验证共享与隔离的绝对正确性。 |

---

## 6.2 真实工作负载与三种 RL 调度策略

所有端到端实验均采用仓库内**预先冻结的真实 DeepSeek 交互式代码修复轨迹**（测量不包含在线 LLM 推理，也不额外扫描文件制造人为缓存共享；保留原始轨迹中的失败探索与预期失败测试，要求两侧执行结果逐字节一致）。

### 三个代表性代码仓库（覆盖不同语言运行时与 I/O 特征）
每个任务包含 **1 条主干（`backbone`，5 段）+ 3 条 `early` 分支（在第 2 段结束点 `S1` 分叉）+ 3 条 `late` 分支（在第 4 段结束点 `S2` 分叉）= 7 条逻辑 rollout**：

```mermaid
flowchart LR
  P12["第 1–2 段：仓库调查与复现"] --> S1["切点 S1 (early 起点)"]
  S1 --> E1["early_1..3 后缀"]
  S1 --> P34["第 3–4 段：候选补丁与聚焦测试"]
  P34 --> S2["切点 S2 (late 起点)"]
  S2 --> BF["backbone_finish"]
  S2 --> L1["late_1..3 后缀"]
```

| 仓库任务 | 语言与生态 | I/O 与工作集特征 | 7 分支主干/BPO 实际命令数 | 特殊分支结构 |
| :--- | :--- | :--- | :---: | :--- |
| **Xarray #6992** | Python / pytest（科学计算） | 大型 Python 依赖树（NumPy/Pandas/Xarray），文件缓存体积最大 | 104 条（GRPO 230 条） | 各分支在 S1/S2 立即分歧 |
| **Sphinx #7590** | Python / pytest（文档构建） | 密集小 Python 源码文件读取与 C++ domain 解析 | 104 条（GRPO 230 条） | 各分支在 S1/S2 立即分歧 |
| **Prettier #6604** | Node.js v16 / Jest（JS/TS） | 大量 `node_modules` 散碎文件与 Jest 快照测试 | 84 条（GRPO 189 条） | 3 条 early 共享 `early_inspect`、3 条 late 共享 `late_inspect`（TVCache 可额外复用） |

### 三种 RL 调度策略（`idaxfs` 18 场景矩阵与 `IDAX_sandbox` 多分支图）
- **GRPO（独立并发）**：为每条 rollout 独立冷启动沙箱并从头执行完整路径（0 次保存、0 次恢复），纯检验跨独立 VM 的基础只读文件共享能力。
- **BPO（主干先探、分支并发）**：主干顺序推进并在 S1、S2 保存 2 次快照，完成后并行恢复全部 early/late 子沙箱执行后缀（2 次保存、4/7 轨迹分别 3/6 次恢复）。
- **并发 TVCache（最长公共前缀树）**：沿前缀树复用最长公共前缀并递归并发推进子树（Prettier 7 轨迹可额外复用 `early_inspect`/`late_inspect`，执行 4 次保存、总命令从 84 条降至 68 条）。
- **Firecracker E1 图拓扑**：模拟真实 4 并发多分支执行——主干跑完前缀 → `early fork` 派生 3 子（4 VM 并发）→ early 结束并回收 3 子 → 执行 `repository snapshot` → `late fork` 派生 3 子（4 VM 并发）→ late 结束并逐字节核验全部 7 条分支补丁与 pytest/Jest 计数。

---

## 6.3 严格公平控制变量

两套实验平台均采用**两层嵌套虚拟化**（L0 物理机提供固定物理核与频率锁定 → L1 专用带补丁 KVM 宿主机隔离运行全部服务与被测沙箱 → L2 为各被测沙箱 VM），避免物理机后台噪声干扰并允许每组运行前精准清空 L1 页缓存：

| 控制项 | AgentENV / Firecracker 论文评估（`IDAX_sandbox`） | 独立文件系统评估（`idaxfs`） |
| :--- | :--- | :--- |
| **L0 物理宿主机** | 双路 Intel Xeon Platinum 8562Y+（503 GiB RAM） | Intel Xeon Platinum 8562Y+ |
| **物理 CPU 锁定与 KSM** | Socket 0 的 16 个物理核固定 **`2.0 GHz`**，`KSM = off` | 24 个物理核固定 **`2.8 GHz`**，`KSM = off` |
| **L1 专用 KVM 宿主机** | `16 vCPU / 24 GiB`，Linux `6.19.9`（带 `KVM_IDAX_SOURCE`） | `24 vCPU / 24 GiB`，Linux `6.19.9`（带 `KVM_IDAX_SOURCE`） |
| **单沙箱 VM 规格** | **`2 vCPU / 2 GiB`**，Firecracker `1.15.1-patch-v1`（`pci=off` + virtio-MMIO） | **`2 vCPU / 3 GiB`**，QEMU `8.2.2`（PCI `incremental-dax`） |
| **Guest 内核与工具** | **双方共用同一 `6.19.9` 内核**与 `tools 0.1.0-idax.5`（E1–E4）/ `0.1.0-idax.10`（`fork_compact` F1–F4） | **双方共用同一 `6.19.9` 内核** |
| **存储与内存对齐** | 正文 `O_DIRECT`（每阶段核验 FD flags）+ durable `FLUSH`；关闭 pool、DAMON、压缩；开启 dirty tracking 与 free-page reporting | 正文 `O_DIRECT` + durable `FLUSH`/`FUA`；完整 RAM/device 持久保存 |
| **执行顺序与重复** | 每组前清空 L1 页缓存；严格**串行交替顺序**（`O→I / I→O / O→I`）；E1 每侧 **3 轮**，E2/E3/E4 每侧 **2 轮**（共 40 组） | 每组前清空 L1 页缓存；严格**交替顺序**（`O→I / I→O`）；每侧 **2 轮**，汇总取中位数并保留 `[min, max]` |

> **公平性核验细节**：Firecracker 论文评估中，由于初始 6 组 Xarray 预跑在只读 `cat ... | head` 管道处出现 1 次 `SIGPIPE`（退出码 `141` vs `0`，stdout/stderr 逐字节相同），项目按严格口径**将整批 6 组预跑全部排除**（独立归档于 `excluded_preflight.json`），在双侧对称开启 `IDAX_REPLAY_DRAIN_HEAD=1` 后完整重跑，绝不混合批次或挑选样本。

---

## 6.4 精确指标口径（如何科学地统计内存、时延与共享铁证）

### 1. 内存指标（四维互补，绝不混用 RSS 虚报共享）
1. **宿主总物理内存（Host PFN 并集，MiB）**：
   - 在各关键阶段暂停被测 VM 后，枚举 L1 服务 cgroup 内所有进程（VMM、存储后端、broker/控制器）的驻留页，加上全部相关镜像正文、索引和 RAM 快照层文件的驻留页（先 `mincore` 确认驻留再查 `/proc/<pid>/pagemap`，**绝不主动读入冷页**），按**宿主机物理页帧号（Host PFN）严格去重求并集**。
   - **口径说明**：同一宿主机物理页被 7 个 VM 共享时只计 1 次；取各采样阶段的最大值，称为**采样最大值**（不含全部内核 slab/EPT，不等同于连续峰值）。
2. **文件数据缓存物理并集（File Cache PFN Union，MiB）**：
   - 在 guest 内通过 `/proc/kpageflags` 与 `/proc/kcore`（结构体偏移由同一内核配置编译验证，不读取工作负载文件正文）识别普通文件缓存页，映射至宿主 PFN，并与宿主机只读来源正文驻留页取并集去重。
3. **执行连续峰值（`cgroup v2 memory.peak`，MiB）**：
   - 直接读取内核 cgroup v2 连续记账峰值，包含瞬时交接/并发恢复峰值与可记账内核内存，与 PFN 并集相互印证。
4. **内存时间积分（`GiB·s`）**：
   - 以 `50 ms` 周期采集 `cgroup memory.current` 做梯形积分，反映全生命周期的持续内存占用成本（在 Firecracker 评估中明确标注包含轨迹安装、PFN 采样与早期分支退役，不含最后下载与清理）。

### 2. 生命周期与执行效率指标
- **`start`**：基础镜像已转换就绪后的冷 VM 启动至服务就绪（不含一次性镜像转换；pool 关闭）。
- **`snapshot` 与阶段拆解**：完整快照耗时，同时拆出 `pause`、准备（含 `freeze` / `seal` / `root` / `handoff`）、`save`（RAM/device 写出）与 `GC`。
- **`fork`（Firecracker）vs `restore`（`idaxfs`）**：
  - Firecracker `early/late fork` 记录**一次请求并行创建 3 个子沙箱、全部就绪的端到端墙钟**（包含父捕获 + 父恢复 + 3 子并行恢复）；
  - `idaxfs` 区分单 child 平均 `restore ready`、最慢 `restore` 与 `恢复区间并集`。
- **工具累计墙钟与工具 CPU**：逐条 shell 命令单调时钟之和与 guest 命令进程树 `RUSAGE_CHILDREN` 的 `user + system` 之和。

### 3. 共享与正确性验证口径（直接铁证，不靠猜测）
- **逐页共享铁证**：验证共享机制时，绝不靠 `read()` 用户缓冲区 PFN、RSS 或 KSM 推测，而是对目标文件执行 `mmap` 逐页触碰，核对 **`文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN`** 全链路四元组完全一致（并导出逐页 CSV 存档）。
- **端到端一致性**：直接逐字节比较所有分支最终 `git diff --binary` 补丁、完整命令退出码向量、pytest/Jest 通过/失败计数，并核验销毁后进程、ublk 设备、来源 FD 与 cgroup **零残留**。

---

> **上一篇**：[第 5 章：两阶段实现介绍](05-implementation-overview.md) · **下一篇**：[第 7 章：实验结果与深入分析](07-evaluation-results.md)
