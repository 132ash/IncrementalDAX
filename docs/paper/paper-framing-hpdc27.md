# IncrementalDAX（HPDC ’27）论文大纲（§2–§8 定稿）

本文整理 IncrementalDAX（IDAX）投稿 HPDC ’27 的核心正文大纲（暂不含 §1 Introduction）。整体采用 [RASK（FAST ’26）](../reference/Zhao%20等%20-%202026%20-%20Range%20as%20a%20Key%20is%20the%20Key!%20Fast%20and%20Compact%20Cloud%20Block%20Store%20Index%20with%20RASK.pdf) 的集中式组织范式：**背景与量化动机（§2） → 增量共享 Insight 与基础架构（§3.1） → 三大单一挑战与核心设计（§3.2 & §4） → 工程实现（§5） → 完整评测与部署探讨（§6） → 相关工作与结论（§7–§8）**。完整项目历史优化记录见 [optimization-history.md](optimization-history.md)。

---

## §2 Background and Motivation

### §2.1 Agent Sandboxes and Branching RL Rollouts
- **为什么 Agent 需要微虚机沙箱**：自主编程与数据分析 Agent 需要执行不受信任的命令、安装依赖与编译代码，主流平台（如 Firecracker / AgentENV）采用轻量级 microVM 提供强隔离。为支持高频快照与快速恢复（C/R），现代 Agent 沙箱普遍采用**多层块存储（如 OverlayBD + `ublk`）+ 增量内存快照**架构：写操作落入私有可写上层，检查点时原位封存为只读下层并叠加导出增量 RAM。
- **分叉搜索带来跨分支与跨代共读**：在强化学习采样（RL Rollout）与测试时搜索（如 BPO、PaTR、TVCache）中，多个分支在共同的准备或中间推理步骤后分叉并行探索。父沙箱在运行期下载的数据分片、安装的依赖包与生成的编译产物，会成为多个同代及跨代子分支反复读取的共同输入。

### §2.2 Memory Bottleneck for Agent Sandboxes: Guest Page Cache
- **内存是并发密度的首要瓶颈**：已有研究（如 AgentCgroup）表明，单机内存容量直接限制可同时运行的 Agent 沙箱密度与集群吞吐。
- **Guest Page Cache 占主导地位（量化 Motivation）**：将沙箱客机内存拆分为进程私有匿名内存与文件页缓存（Page Cache），实测显示**文件页缓存占据客机已用内存的大头**：
  - 在多轮 Agent 工作流（早期 Prettier 四轮实验）中，第四轮开始时 AgentENV 客机已用 337.7 MiB，其中文件缓存与块缓冲占 **239.4 MiB（约 71%）**；工具进程退出后这些文件页仍长期驻留。
  - 这些缓存高度集中于**运行时新生成、随后被多分支共读的产物**：例如 C4 主干第 5 步生成约 **301 MiB** 的 22 个数据分片，第 9 步修改脚本但沿用原分片，两个检查点派生的多路后继反复读取同一批分片；Maven 首次保存新增 153,647 个完整页，其中 **22,259 页（约 87 MiB）** 被多台后继 VM 共同读取。每个沙箱各自维护一份私有页缓存，迅速挤占主机并发预算。

### §2.3 Limits of Existing Mechanisms
逐一剖析现有两类主流路线为何无法解决上述瓶颈：

1. **分层块设备 + RAM CoW（如 AgentENV / OverlayBD）**：
   - 即使宿主机存储路径开启 `O_DIRECT` 消除宿主–客机双重缓存，**不同子沙箱之间依然存在严重的冗余客机页缓存**。
   - 借助 RAM 快照的写时复制（CoW），同检查点恢复的兄弟分支虽可偶发继承父代热页，但系统陷入两难：
     - **分叉前不清除缓存**：只要文件页被客机内存压力（如 DAMON）淘汰后重读，或分支从**不同检查点代次**恢复并读取同一未改写产物，读取就会穿透到块设备并在各 VM 私有 RAM 中重建独立副本；同时增量 RAM 快照仍不断导出重复文件字节。
     - **分叉前手动清除缓存**：虽可压低检查点瞬间缓存（上述 Prettier 实验中第四轮初缓存从 239.4 降至 45.7 MiB），却彻底破坏热局部性，迫使所有子分支重复从块设备读入并重建相同缓存（四轮 32 个动作合计执行用时从 **12.13 s 飙升至 22.11 s**，不含保存与恢复）。
2. **PMEM / 静态 DAX 方案（纯 DAX pmem 与 TrEnv-X 基础镜像共享）**：
   - **纯可写 DAX pmem 文件的困境**：若每台 VM 独占一份可写 pmem 镜像，各 VM 物理页无法共享且空间成倍膨胀；若多台 VM 直接共享同一可写 pmem 后备，则会破坏分支间的写隔离与快照一致性；若在每次检查点把新状态重新打包制成只读 pmem 镜像，早期原型仅镜像重建每轮就需 **~3 s**，且无法原样延续父代存活进程。
   - **静态基础镜像 DAX + 块上层（如 TrEnv-X）的退化**：仅预制只读基础镜像通过 DAX 共享，**所有运行时新生成的私有写产物全部退化到可写块上层**，重蹈分层块设备的冗余页缓存覆辙；此外，在典型联合文件系统（如 OverlayFS）路径下，对基础镜像中 64 MiB 文件仅修改 **4 KiB** 就会触发整文件 copy-up，连未修改的 99.99% 也彻底脱离共享路径。

---

## §3 IDAX Overview

### §3.1 Core Insight and Incremental Sharing Architecture
- **Core Insight（Incremental File-Identity Sharing）**：支持快照分叉的沙箱在检查点处**原本就会将父沙箱的私有块写层原位封存为不可变历史层**。这些运行时产物一旦封层，便具备与只读基础镜像完全相同的不可变性。IDAX 直接将每一代原位封存的不可变层提升为宿主页缓存支撑的只读 DAX 共享来源，按不可变文件身份 `(source, offset)` 跨分支、跨代共享未改页，从根本上避免运行时产物退化回私有块缓存，同时将后续修改按页隔离在各自私有缓存中。
- **基础架构（基于 AgentENV + 标准未修改 KVM）**：对外 API 零变更、无需物理持久内存、无需修改宿主 KVM 内核，由三部分组成基础骨架：

```mermaid
flowchart LR
    subgraph Storage["存储侧（OverlayBD 扩展）"]
        U["私有可写 Upper"] -->|原位封层<br/>零正文拷贝| S["不可变封存层<br/>(保留宿主机 inode)"]
        S --> R["增量块索引（CoW 根 R0 / R1）"]
    end

    subgraph VMM["虚拟化侧（Firecracker + 标准 KVM）"]
        AP["单一只读共享映射窗口<br/>(独立于 GuestMemory)"]
        MEM["GuestMemory<br/>(私有 RAM + 增量 RAM 快照)"]
    end

    subgraph Guest["客机侧（Linux ext4）"]
        HPC["混合页缓存（Hybrid Page Cache）<br/>共享只读条目 ⊕ 私有可写 folio"]
    end

    S -- "只读映射（宿主页缓存跨 VM 去重）" --> AP
    HPC -- "读缺页解析版本根" --> R
    HPC -- "按页只读映射" --> AP
    HPC -- "写时按页 CoW 私有化" --> MEM
    MEM -- "块写回" --> U
```

- **端到端运行示例**：父沙箱写入文件 `[p, q]` 并保存 $R_0$ 后退出；$A, B$ 从 $R_0$ 恢复，$B$ 仅改写 `q → q'` 并保存 $R_1$ 派生 $B_1, B_2$。
  - **混合页缓存底座**：扩展 Linux `ext4` 原有页缓存（`i_pages` XArray），使同一文件内页级并存**只读共享条目**与**普通可写 `folio`**。修改 `q` 仅按页私有化 `q`，未修改的 `p` 保持共享，杜绝整文件 copy-up。
  - **跨代共享**：$A$（根 $R_0$）与 $B_1, B_2$（根 $R_1$）对 `p` 解析到同一封存层与偏移，通过各自 Firecracker 的只读共享映射窗口映射到**同一宿主机物理页缓存帧**——即使父 VM 已退出或客机缓存曾被淘汰亦然。

### §3.2 Challenges and Approaches
将上述增量共享架构高效落地到并行分叉负载与标准 KVM 上，面临**三个单一、正交的核心挑战**（分别位于检查点、运行时、多代演化阶段）：

| 挑战（单一问题） | 核心设计（§4） | 对应可调参数 |
| :--- | :--- | :--- |
| **Challenge 1：Checkpoint 切换开销**<br>避免在并行分叉关键路径上引入显著保存开销 | **§4.1 双向增量检查点切换**<br>① 存储侧：原位封层与 CoW 增量块索引<br>② 内存侧：稀疏写位图驱动的增量交接（含旧帧剥离） | `IDAX_HANDOFF_BUDGET_US` |
| **Challenge 2：标准 KVM 运行时访存开销**<br>避免在标准 KVM 混合页缓存上引入显著读写与缺页开销 | **§4.2 混合感知预读与标准 KVM 按需预填**<br>① 混合感知的解耦预读<br>② 访问模式引导的标准 KVM 预填 | `IDAX_RESTORE_PREFAULT_BYTES` |
| **Challenge 3：多代演化与保共享回收**<br>消除多代空间膨胀的同时避免压实破坏跨代物理共享 | **§4.3 保身份选择性压实与跨层安全 GC**<br>① 保身份选择性压实（含跨分支搬迁复用）<br>② 跨层协同退役与有界后台回收 | `IDAX_COMPACT_MIN_LIVENESS` |

---

## §4 IDAX Design

### §4.1 解决 Challenge 1：双向增量检查点切换
- **挑战（单一问题）**：检查点直接位于并行分叉的关键路径上。每次保存既要把本代新写磁盘块发布为可共享版本，又要把仍滞留在客机普通 RAM 页缓存中的新写文件页切换为共享映射；若重制镜像、推送全盘文件列表或遍历全部驻留缓存，保存开销将随历史规模线性膨胀，而放任旧缓存滞留 RAM 又会导致热/冷分支物理帧分裂并向增量 RAM 快照导出数百 MiB 废弃数据。
- **核心设计（存储与内存对称的 `O(Δ)` 增量机制）**：
  1. **存储侧：原位封层与 CoW 增量块索引（In-Place Sealing & CoW Block Index）**：保留封存正文原宿主机 inode 与数据偏移（零正文拷贝）；采用 4 KiB 粒度的 CoW 基数块索引（`IDAXBLK1`），检查点仅沿本代修改块路径增量追加新节点（`O(Δ_blocks)`），启动与保存均无需扫描或推送文件列表。
  2. **内存侧：稀疏写位图驱动的增量交接（Write-Indexed Incremental Handoff）**：运行期在客机轻量化记录本代私有修改页坐标（稀疏写位图，页被淘汰或布局失效即自动移除，元数据仅 KB 级）。检查点发布新根后，依托混合页缓存的页级共存能力，**仅遍历本代写位图（`O(Δ_pages)`）** 在可调时间预算 `IDAX_HANDOFF_BUDGET_US` 内将洁净驻留页原位换绑为共享只读条目；同时通知 VMM 丢弃被替换的旧客机物理页框，使已封存字节不再被重复导出进增量 RAM 快照。

### §4.2 解决 Challenge 2：混合感知预读与标准 KVM 按需预填
- **挑战（单一问题）**：在标准未修改 KVM 上运行混合页缓存面临尖锐的运行时性能与共享权衡——通用操作系统预读无法区分共享只读层与私有新写文件，启用会把冷共享数据拉回私有 RAM 破坏共享，禁用又会重创私有文件顺序扫描吞吐；同时，无宿主 KVM 定制扩展时，纯按需 4 KiB EPT 缺页会拖慢冷读与恢复后首访，而盲目预填又会浪费恢复时间与宿主内存（分叉负载中父代写页超过 90% 不会被单子分支重读，且存在大量已交接页随机重访）。
- **核心设计（预读与预填协同）**：
  1. **混合感知的解耦预读（Hybrid-Aware Decoupled Readahead）**：按数据属性解耦混合页缓存的预读路径——对私有新写文件完整保留 Linux 原生自动预读，并对本代已脏前缀直接短路跳过块索引查询；对不可变共享区间则以基于块索引的批量区间激活（单次遍历合并连续块区间）替代通用块预读，在不污染私有缓存的前提下保持共享批量解析效率。
  2. **访问模式引导的标准 KVM 预填（Workload-Aware Standard-KVM Prefaulting）**：完全依托标准 `KVM_PRE_FAULT_MEMORY` 机制，根据分叉访问特征精准预填——在**恢复期**按最长连续热段优先、在严格字节预算 `IDAX_RESTORE_PREFAULT_BYTES`（默认 128 KiB）内完成关键预热，消除大额预填长尾；在**运行期**区分随机重访与冷顺序流，对已交接完整页的重访走快路径零提示直通，仅对确认的冷顺序访问渐进提交有界预填，避免冗余 VM-exit 风暴。

### §4.3 解决 Challenge 3：保身份选择性压实与跨层安全 GC
- **挑战（单一问题）**：在长程多代分叉树中，反复覆写与剪枝会不断堆积低存活封存层、索引节点与退役窗口绑定，造成空间膨胀并最终触及索引/绑定槽位上限；然而，增量 DAX 的跨 VM 物理内存共享依赖稳定的宿主机文件身份 `(inode, offset)`，传统 LSMT 合并式压实将历史层重写为新文件会立即撕裂活跃老分支与新后继之间的热页共享。
- **核心设计（保共享压实 + 跨层安全回收）**：
  1. **保身份选择性压实（Identity-Preserving Selective Compaction）**：永不搬迁受保护的基础层，对之上每一封存层维护精确存活率。仅当低存活层（`< IDAX_COMPACT_MIN_LIVENESS`，默认 30% 且可回收死空间达标）或活来源/节点数逼近槽位预算时触发压实，**只搬迁入选低活层的残余活页**，**所有高活层原位保留原始 inode 与偏移**以 100% 维持老/新分支的热页共享；同时支持延迟首迁与跨分支搬迁提示复用，使同源兄弟分支压实后共享同一输出体。
  2. **跨层协同退役与有界后台回收（Cross-Layer Safe Retirement & Bounded GC）**：在客机混合页缓存、VMM 只读共享映射窗口与宿主机存储三层间协同退役——切根后客机选择性排空退役绑定的共享条目，VMM 仅在绑定引用归零后释放映射槽位，宿主侧后台回收器按固定小步长预算渐进清理不可达文件，在收敛空间的同时避免阻塞在线执行或破坏活跃分支。

---

## §5 Implementation

*(仅交代工程落地与安全完备性细节，不计入 §6.4 / §6.5 敏感性与消融。)*

1. **无侵入 AgentENV 集成**：进程内 Rust Broker、单进程合并启动（`native-serve-hybrid`）、VSOCK 共享截止时间重连与加速 RCU，对外 CLI/HTTP 接口零变更。
2. **Linux VFS 共享路径完备性**：处理 `splice`（`copy_splice_read`）、封存 EOF 尾页窗口直读、稀疏空洞零填与 `fadvise`，覆盖 Linux VFS 旁路避免意外回退到私有页缓存。
3. **跨层一致性与安全护栏**：Firecracker 暂停静止屏障上的 `pagemap` 复核（防止已丢弃页框在暂停前被复用而误写 `ZERO`）；按需 2 MiB `dev_pagemap` 登记；退役排空中的 GUP pin/`VM_LOCKED` 保守跳过与宿主回收的事务锁/`flock`/原生包生命周期解耦。

---

## §6 Evaluation

### §6.1 Experimental Setup
- **环境与工作负载**：6 个真实 Agent 工作负载（Maven、fastText、C4、Cython、Xarray、PDF.js）× 3 类并行分叉拓扑（BPO、PaTR、TVCache），共 18 张冻结分叉图；固定主机核、内存上限与冷态基线，逐动作核验执行反馈与隔离等价性。
- **基线选择**：主实验全部保持各系统的**自然默认缓存状态**，对比 `AgentENV`（原生 OverlayBD + RAM CoW；说明其兼容 E2B API 且针对分叉增强，代表更强的无 DAX 生产级基线）、`Base-DAX`（基于 TrEnv 实现的仅基础镜像共享同栈代理）与 `IDAX`。

### §6.2 Overall Performance
- 6 个工作负载 × 3 类分叉图的整组峰值内存（GiB）、时间加权平均内存（GiB）、内存时间积（GiB·s）、平均工具时延（ms）与整图墙钟（s）全景对比（当前 48/54 格实测见 [主表](../../evaluation/test1-e2e/README.md)）。

### §6.3 Scalability and Deployment Density
- 固定主机 CPU、内存与反馈时限，在 `AgentENV`、`Base-DAX` 与 `IDAX` 上饱和混合部署多张分叉图并逐步加压，对比最大可持续并发度、集群吞吐（按时完成的分支数/秒）、尾延迟与 OOM 拐点。

### §6.4 Sensitivity Analysis and Case Studies（纯设计相关）

#### §6.4.1 两大核心设计参数敏感性（直接对应 §4.1 与 §4.2）

| 参数 | 对应设计 | 代码真实开关（默认） | 扫描点建议 | 选取负载 | 观测权衡 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **参数 1：检查点交接时间预算** | **§4.1 稀疏写位图增量交接** | `IDAX_HANDOFF_BUDGET_US`（[broker_capture.rs](../../IDAX_sandbox/src/agentenv/broker_capture.rs)，默认 `0` = 不限时） | `1 ms`、`5 ms`、`20 ms`、`50 ms`、`100 ms`、`∞ (0)` | **Maven TVCache**、**C4 TVCache** | 检查点交接/保存耗时 vs. 整组峰值内存与增量 RAM 导出量 |
| **参数 2：标准 KVM 恢复预填预算** | **§4.2 标准 KVM 按需预填** | `IDAX_RESTORE_PREFAULT_BYTES`（[broker.rs](../../IDAX_sandbox/src/agentenv/broker.rs)，默认 `128 KiB`） | `0`、`64 KiB`、`128 KiB`、`512 KiB`、`2 MiB`、`8 MiB`、`16 MiB` | **C4 TVCache**、**Maven TVCache** | 子沙箱恢复时延（`restore-ready`）vs. 恢复后首条及平均 TOOL 时延（验证 `128 KiB` 甜区） |

#### §6.4.2 缓存策略 Case Study 与应用形态分析
1. **AgentENV 清缓存 vs. 不清缓存 Case Study**：在代表图（Maven / C4 / Xarray TVCache）上对比 `AgentENV`（默认保留缓存）、`AgentENV-Drop`（保存前手动清缓存）、`Base-DAX` 与 `IDAX`，实证“保留缓存浪费内存、清缓存重创工具时延，而 IDAX 同时兼得低内存与低时延”。
2. **手搓受控微基准（应用形态分析）**：
   - **读写比 & 局部覆写比例**：扫描 `R:W`（`100:0 / 90:10 / 50:50 / 10:90`）与局部改写比例（`0% / 1% / 10% / 50% / 100%`），验证混合页缓存页级 CoW 优势与高覆写边界；
   - **分叉形态与分支扇出度**：扫描并行分支数（`2 / 4 / 8 / 16`）与单代宽分叉 vs. 多代深分叉，验证 IDAX 跨代共享内存的近常数扩展性；
   - **历史工作集规模 vs. 本代小增量**：固定本代写 100 文件，扩展历史文件数 `1k → 10k → 50k`，验证 §4.1 `O(Δ)` 双向增量检查点耗时不随历史规模增长。

### §6.5 Ablation Study（纯设计逐步累加，不计入 §5 实现）

选取 3 张等预算的代表 TVCache 图——**Maven TVCache**（重增量长构建）、**C4 TVCache**（大文件跨代共读）、**Xarray TVCache**（低增量对照），从 `AgentENV` 起步逐步累加核心设计（上排报峰值内存与 GiB·s，下排报平均 TOOL 时延与 Checkpoint 耗时）：

| 步序 | 累加配置 | 本步加入的核心设计 | 对应章节 | 实验执行控制说明 | 预期观测效果 |
| :---: | :--- | :--- | :---: | :--- | :--- |
| **0** | **`AgentENV`** | 上游基线（OverlayBD + RAM CoW） | §2 | `agentenv-upstream`（`A`） | 整体内存与时延起点 |
| **1** | **`+ Base-Image DAX`** | 仅基础镜像只读共享（剥离静态共享与同栈基线） | §2.3 对照 | 同栈 `S`（`IDAX_INCREMENTAL_DAX=off`, `IDAX_CAPTURE_HANDOFF=off`） | 基础库共享带来首波峰值下降，但运行时新产物仍重复 |
| **2** | **`+ Incremental Sharing`** | **§3.1 混合页缓存 + §4.1 存储侧原位封层与 CoW 增量块索引**（按需映射；关交接、关定制预读与预填） | §3.1 + §4.1（存储侧） | 开启 `IDAX_INCREMENTAL_SEAL=on`、`IDAX_INCREMENTAL_DAX=on`（且从本步起统一纳入底层的低阶空闲页报告能力并贯穿 Step 2–5 保持一致），关闭交接/定制预读/预填 | 跨代/淘汰重读开始共享，内存进一步下降；纯 4 KiB 缺页与未优化读路径使工具时延上升 |
| **3** | **`+ Write-Indexed Checkpoint Handoff`** | **§4.1 内存侧稀疏写位图增量交接（含旧帧 RAM 剥离）** | §4.1（内存侧） | 开启 `IDAX_CAPTURE_HANDOFF=on`、`handoff_mode=3`、`discard_handoff=Y`、`IDAX_RAM_ZEROED=on`（仍关定制预读与预填） | **峰值内存、GiB·s 与增量 RAM 导出大幅下降**，检查点查询维持毫秒级；但旧 RAM 释放后冷读时延在标准 KVM 上凸显 |
| **4** | **`+ Hybrid-Aware Decoupled Readahead`** | **§4.2 混合感知解耦预读**（私有原生自动预读 + 脏前缀短路 vs. 共享批量激活） | §4.2（预读） | 开启 `native_ra` + `light_read`，保持预填关闭（`standard_prefault=off`, `IDAX_RESTORE_PREFAULT_BYTES=0`） | 保持 Step 3 低内存不变，收回私有文件扫描与写后读时延 |
| **5** | **`+ Workload-Aware Prefaulting (Full IDAX)`** | **§4.2 标准 KVM 访问模式引导预填**（重访过滤冷顺序流 + 128 KiB 最长段恢复预填） | §4.2（预填） | 完整默认 `IDAX`（`standard_prefault=ahead`, `restore_order=longest`, `IDAX_RESTORE_PREFAULT_BYTES=131072`） | 内存几乎不变，**彻底收回标准 KVM 跨代共享冷读与恢复首访时延**，追平或优于基线 |

*(注：§4.1 内部对比——稀疏写位图 vs. 全驻留扫描 [访问 inode 41,713→24、查询 −95.7%] 以及原位 CoW 索引 vs. 重制镜像——可在 Step 2/3 旁以精简对照表一句话佐证。)*

### §6.6 IDAX 实际部署（Applicability and Deployment）

单独一节系统探讨 IDAX 在真实生产长程与在线 Agent 部署中的两大核心关切：

1. **长程多代任务中的定制 GC 效果（验证 §4.3）**：
   - 在 12+ 代连续覆写、且老兄弟分支与新派生后继共存的长程轨迹上，对比四种配置：
     - **`GC Off`**（不回收、不压实）：磁盘占用与来源槽位持续线性膨胀（12 代达 ~388 MiB，超 256 代触顶）；
     - **`+ Background GC Only`**（仅后台可达性回收，关压实：`IDAX_COMPACT_MODE=off`）：少量残余钉死整块大层，磁盘难以收敛；
     - **`+ Full-Suffix Compaction`**（传统全后缀压实：`IDAX_COMPACT_SELECTIVE=off`）：虽收敛磁盘，但拷贝 128.5 MiB、立刻制造 **64 MiB 热页重复**并将老/新分支 16,384 热页共享清零；
     - **`+ IDAX Selective GC`**（`IDAX_COMPACT_SELECTIVE=on` + 跨层安全退役与有界后台回收）：磁盘稳态收敛在 **~65.5 MiB**、拷贝量仅 **0.12 MiB**、热页重复 **0 MiB**、老/新热页共享 **100% 保持**、GC 单步中位 **< 0.9 ms**。
   - **GC 阈值敏感性**：在同一长链上扫描 `IDAX_COMPACT_MIN_LIVENESS`（`0.10 / 0.30 / 0.60 / 0.90`），展示磁盘回收率 vs. 压实拷贝量与共享保持率的权衡（另可附 `IDAX_COMPACT_REUSE_DIR` 跨分支压实复用效果）。
2. **在线大模型部署下的端到端开销占比（Checkpoint/Restore vs. LLM 推理时间）**：
   - 拆解对比 `AgentENV` 与 `IDAX` 的 Checkpoint、Restore 及工具执行耗时，并叠加真实在线采样轨迹中的大模型推理与等待时间，绘制端到端时间占比分解图；
   - 证明在真实在线部署中，IDAX 双向增量检查点引入的绝对时延差在整条 Agent 轨迹中占比极低，可被模型推理时间有效掩盖，在不影响在线用户体验的前提下大幅提升单机并发部署密度。

---

## §7 Related Work & §8 Conclusion

- **§7 Related Work**：按三条脉络展开——（1）Agent 沙箱与微虚机快照（Firecracker、AgentENV、E2B、REAP/Catalyzer）；（2）跨 VM 内存/页缓存共享与 DAX（KSM、RAM CoW、TrEnv-X；**正面对比同期工作 Shale [arXiv:2612.20824]**：Shale 走修改宿主 KVM + 客机纯 FS-DAX 写陷阱路线，IDAX 走**标准未修改宿主 KVM** + 客机混合页缓存路线，保留原生缓冲写与 OverlayBD 生态，并独特解决双向增量切换、混合解耦预读/标准 KVM 预填与多代保共享 GC）；（3）分层存储压实与快照 GC（OverlayBD/LSMT、容器镜像与日志文件系统 GC）。
- **§8 Conclusion**：回扣增量共享核心洞见与三大核心设计闭环，总结内存节省、并发密度提升与在线部署适用性。

---

## 附：11 页篇幅建议（ACM `sigconf`，HPDC ’27）

| 章节 | 建议篇幅 |
| :--- | :---: |
| §1 Introduction（含标题、摘要与 *Relevance to HPDC Community*，待后续撰写） | 2.0 页 |
| §2 Background and Motivation | 1.5 页 |
| §3 IDAX Overview（§3.1 架构 + §3.2 挑战总览） | 1.25 页 |
| §4 IDAX Design（§4.1 + §4.2 + §4.3） | 2.75 页 |
| §5 Implementation | 0.5–0.75 页 |
| §6 Evaluation（§6.1–§6.6） | 3.0–3.25 页 |
| §7 Related Work & §8 Conclusion | 0.75 页 |
