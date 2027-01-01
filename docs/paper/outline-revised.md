# IncrementalDAX: Cross-Generation File Page Sharing for Parallel Agent Rollouts

**Paper Type: Regular**

> **论文要回答的问题**　同一台主机上，从不同检查点恢复的沙箱能否共享运行时生成的文件页，同时独立修改、保存和再次分叉？完成相同的并行探索，能省多少内存，代价落在哪一步？

## Abstract

父沙箱只安装一次依赖，后继却可能把同一版本分别读进各自的页缓存。IncrementalDAX（IDAX）利用检查点封存写层时产生的不可变性，把发布文件版本和建立页映射分开。保存时原位封层，后继按需共享同一版本的文件页。父代已经缓存的页可直接转为只读映射，后继修改时再按页隔离。在五张四路分叉图的单轮工程回放中，相比保留父缓存、仅对基底使用 DAX 的同栈对照，IDAX 的整组峰值内存低 0.50%–23.64%，整图用时从缩短 1.53% 到增加 1.51%（§6.2）。

## 1 Introduction

1. **动机。** 用 [C4 分叉图](../../evaluation/test1-e2e/c4/batches/YCLoDQq2/ACCEPTANCE.md)开场。主干第 5 步写出约 301 MiB 的 22 个分片，第 9 步改了脚本却沿用原分片。两个检查点各派两路，三路要读这批分片，复制目标和解码结果各自私有。图 1 标出文件版本、读者和并行时段。
2. **现有方法的局限。** 块快照能复用磁盘数据，RAM 写时复制（CoW）能继承父代热页，静态直接访问（DAX）能共享预制镜像。来自不同快照的分支未必继承同一份缓存，淘汰后各自重读还会产生新的副本。
3. **洞见与贡献。** 检查点已经把私有写层变成不可变的历史层。IDAX 原位发布这一层，让后继按块版本共享未改页，用写入索引把合格的驻留页交接给新版本，并在整理历史时保留仍被复用的来源。
4. **方法与制品。** 在标准 KVM 上实现原型。固定工具轨迹和分叉，排除模型等待，核对每步反馈。相同四路并发下，Maven 长构建的峰值比保留缓存的对照低 23.64%，低增量的 Xarray 仅低 0.50%。交代代码、冻结图与复算脚本的可用范围，公开承诺待作者确认。
5. **限制。** 共享限于同机、同源的干净范围。已继承热页、重写频繁或新增数据少时，收益可能很小。保存时还要付出写回和交接成本。
6. **Relevance to HPDC Community.** 并行搜索的不同分支独立计算，却反复读取共同祖先的中间结果。每增加一个读者，需要多少额外内存，直接影响一台主机能容纳多少并发分支。保存与恢复又可能延长整波的关键路径。本文同时考察这两项成本。

## 2 Background and Motivation

### 2.1 Agent Sandboxes and Branching Rollouts

Agent 在独立虚机里执行不受信任的命令。强化学习采样与测试时搜索可以在共同的准备步骤后分叉，让不同分支分别尝试修复方案。以 [AgentENV](https://arxiv.org/abs/2612.35218) 的 [OverlayBD 路径](../implementation/01-codebase-guide.md#与原生-agentenv-的差异)说明检查点如何保存磁盘、内存与设备状态。父 VM 退出后，后继从同一状态恢复，各自持有可写层。

### 2.2 How Much Memory Is at Stake?

[AgentCgroup](https://arxiv.org/abs/2602.09345) 的测量表明，内存会限制 Agent 的并发度。在沙箱里，**文件缓存本身就能占去大半已用内存**。图 2 展示[早期 Prettier 四轮实验](../../moti/results/exp2-multi-rounds/summary.md)。第四轮开始时，AgentENV 客机已用 337.7 MiB，其中文件缓存和块缓冲占 239.4 MiB，约 71%。安装、编译和测试会读入大量依赖与中间文件。工具进程退出后，这些页仍可能驻留。多个客机各留一份时，文件缓存就会挤占新分支可用的内存。

### 2.3 Why Existing Mechanisms Fall Short

- **分层块设备与 RAM 写时复制。** 宿主 Direct I/O 可减少宿主与客机的双重缓存。保留父 RAM 能让兄弟分支继承热页，但从不同检查点恢复或淘汰后重读，仍可能各建一份缓存。保存前清理又把代价推给后继。上例中，清理后第四轮初的缓存降至 45.7 MiB，四轮 32 个动作的合计用时却从 12.13 增至 22.11 秒，不含保存和恢复。
- **静态 DAX。** 每台 VM 独占一份 pmem 镜像会分散宿主缓存，直接共写同一后备又会暴露私有修改。[TrEnv-X 图 16](https://arxiv.org/pdf/2509.09525#page=21) 让各 VM 共享只读基底，但运行时新装的依赖留在私有块层。在[独立的 OverlayFS 测试](../../improvements/standard-kvm/results/evidence/file_pmem.csv)中，仅修改 64 MiB 文件中的 4 KiB 就触发了整文件复制。连未改的部分也离开了原来的共享路径。

### 2.4 Insight and Challenges

**Insight.** 父代的私有输出，常常是后继的共同输入。[历史 Maven BPO](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/versions.csv) 首次保存时，基底共享组跟踪到 153,647 个新增完整页，其中 22,259 页后来被多台 VM 读取，约 87 MiB。**检查点一旦封存写层，这些运行时产物就具备了与只读基底相同的不可变性。** 因此，发布可共享的版本与建立具体的页映射可以分开。已驻留的页可以在保存时交接，其余页等后继实际读取时再映射。

**朴素方案为何昂贵？** 最直接的做法是每次保存都把新状态制成只读 pmem 镜像。[早期四轮实验](../../moti/results/exp2-multi-rounds/trenvx/summary.md)中，仅镜像重建每轮就要约 3 秒。即使[只重制本代写层](../../moti/experiments/exp3-RL-fork/checkpoint_dax.py)，仍要打包文件、创建 ext4 镜像并重新写入数据。这个[分叉原型](../../moti/results/exp3-RL-fork/summary.md)还需从干净模板启动，无法原样延续父代进程。

**Challenges of Incremental Sharing.** 若直接把每次封存的写层用作 DAX 来源，就要解决四个问题。

1. **检查点停顿。** 后继必须等父代保存完成才能启动。如何保留进程状态并让新层立即可用，又避免在这条关键路径上复制正文、遍历全部文件？
2. **局部改写。** 封存层只记录发生变化的块。同一文件的相邻页可能来自不同代。怎样让子代只为自己修改的页付出私有化成本，又让其他页继续跨代共享？
3. **驻留页重复。** 封层改变了磁盘版本，父 RAM 里却仍有一份热数据。如何保留热页的可访问性，又避免重复导出这些字节或在保存时扫描整个缓存？
4. **历史层回收。** 一页有效数据就能让整层无法删除。搬走它又可能让新旧分支各占一份宿主页。怎样回收空间并尽量维持共享？

## 3 IDAX Overview

### 3.1 Architecture and Workflow

**图 3 画出两条数据路径和一个共同的版本索引。** 客机 ext4 把修改写入每台 VM 私有的块设备上层。宿主存储服务为每个检查点维护一个块索引根。读取时，客机用该根查找封存数据，Firecracker 将合格范围只读映射到客机。私有写层和只读映射共同提供同一个可写文件系统。

沿图走一轮分叉。父代写入 `p, q`，保存 R₀ 后退出。A 和 B 从 R₀ 恢复，B 只改 `q`，保存 R₁ 后退出。A 读到 `p, q`，从 R₁ 恢复的 B₁ 和 B₂ 读到 `p, q′`。图中三个读者的 `p` 指向同一宿主页，`q` 和 `q′` 指向各自版本。

### 3.2 Solutions to the Challenges

| 操作 | IDAX 的关键选择 | 对应设计 |
| --- | --- | --- |
| 保存 R₁ | 原位封存写层，只更新受改写影响的索引路径，后继凭一个新根就能找到完整版本 | §4.1 原位发布 |
| A 与 B₁ 读取同一文件 | 用快照根选择版本，用不可变来源和页偏移识别可共享的页 | §4.2 按页共享与写隔离 |
| B 的 `q′` 仍在缓存中 | 写入时记位置，封层后验证来源，把合格缓存页替换为只读映射，再决定能否归还旧 RAM | §4.3 按写入索引交接 |
| 多代分叉后整理历史 | 只搬迁选中层的有效数据，保留其他来源的文件身份 | §4.4 保留共享的回收 |

## 4 IDAX Design

### 4.1 Publishing a New Version in Place

**让刚刚写完的文件直接成为下一代的共享后备。** 上游 AgentENV 已经能封存写层。IDAX 让[封存后的数据文件](../../idaxfs/dependencies/agentenv.patch#L609-L676)保留宿主 inode 和偏移，并为客机发布可按需查询的块索引根。R₁ 通过写时复制更新基数树中通向 `q′` 的路径，沿用 R₀ 中指向 `p` 的记录。普通封层无需搬运正文，也无需提前列出所有可共享文件。冻结写回、索引更新和持久化仍计入保存时间。

### 4.2 Sharing Unchanged Pages across Diverging Files

**两个不同版本的文件，可以只在发生分歧的页上占用两份内存。** 缺页时从 [ext4 文件偏移解析出磁盘块](../../idaxfs/linux/idax/native_block.inc)，用当前根找到不可变后备文件及偏移。即使父 VM 已退出、客机缓存已淘汰，A 和 B₁ 重读 `p` 时仍可找到同一页。

[同一文件的页缓存](../../idaxfs/linux/idax/native_cache.c)允许只读共享范围与私有缓冲页并存。B 写 `q` 时只拆出这一页，部分写保留未覆盖字节，整页覆盖可跳过旧读。私有修改优先于历史映射。不满足映射条件时走普通文件系统路径，同一版本的两条读路径必须返回相同字节。

### 4.3 Handing Off Resident Pages at Checkpoint

**仅有按需映射还不够。** 如果 B₁ 命中从父 RAM 继承的 `q′`，B₂ 却在淘汰后从封存层重读，两路仍可能持有两份相同数据。[早期 Maven 双分支诊断](../../improvements/rollouts/sharing/refill/results/ACCEPTANCE.md#物理帧发生了什么)中，单侧重建后仍能与另一侧继承页配对的 1,575 页全部异帧。图 4 展示 IDAX 如何让两路从一开始就指向同一来源。

1. **写入时只记位置。** 文件还可能被截断、覆盖或重新分配块。[稀疏位图](../../idaxfs/linux/idax/native_handoff.inc)只登记本代可能修改的文件页，重复写共用一位，移除和布局失效撤销登记。
2. **封层后才定来源。** 客机确认新根后，[沿位图查找候选](../../idaxfs/linux/idax/native_candidates.inc)，核对版本和驻留状态，将合格的干净页替换为只读映射。批次间检查时间预算。漏记、超时或仍被固定的页保留普通 RAM 路径，后继仍可按需映射。
3. **替换与归还分开决定。** 替换成功后才检查旧 RAM 页能否[定向归还](../../idaxfs/linux/idax/native_discard.inc)。页框在暂停前可能被复用，[暂停后重验](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc)决定显式清零、继承父层或导出正文。恢复时重绑来源，按预算预填热点，核对事务和根代次后解冻。

### 4.4 Preserving Sharing during Garbage Collection

**整理历史层时，复制相同字节也可能破坏共享。** 若把 R₁ 的 `p` 搬到新文件，仍在运行的 A 就无法和新后继共用原页。[选择性压实](../../IDAX_sandbox/src/storage/shared_compact.rs)按来源存活率、可回收空间和文件数预算选层，只搬迁入选层仍有效的数据。未选层保留原 inode 和偏移。旧绑定引用归零后才退役，[后台 GC](../../IDAX_sandbox/src/agentenv/native_gc.rs)继续保护活跃根、发布事务和持有租约的文件。

## 5 Implementation

写清[当前评测构建](../../evaluation/setup/README.md#idax-默认配置) `standard-kvm-batched-report`（`946901b4`）改动的三个位置。AgentENV 管理封层和发布，Firecracker 用标准 KVM 只读内存槽映射宿主文件，guest Linux/ext4 处理按需读与私有写。保留块设备写路径，无需定制宿主 KVM 或物理持久内存。

选两个影响实测的细节。复制时共享源文件，目标仍由每路写入，保留 Linux 自动预读并交代[分散写入时的普通缓存回退](../../improvements/dax-readahead/results/ANALYSIS.md)。[小块空闲页报告](../../improvements/dax-readahead/results/ACCEPTANCE.md#默认配置与回退)让宿主回收 guest 已释放的 RAM，单列它对整组内存的影响。

## 6 Evaluation

### 6.1 Experimental Setup

- **表 1 列工作负载。** 目标为六题各三图。按[同题同批协议](../../improvements/current/SAMPLING_DESIGN.md)依次构建 BPO（主干一至两处分叉）、PaTR（逐代选父）和 TVCache（共享前缀树）。由 Codex 分析真实轨迹，在完整工具边界选点，记录版本、父链、实际读者和失败。标明自然图、人工修订与受控派生，三图复用轨迹，只比较系统成本。
- **表 2 列对照能力。** 拟比较 AgentENV + OverlayBD、E2B、TrEnv-X 的基底共享代理 S 和 IDAX。先核验父退出后同机恢复进程与文件、重复分叉、写隔离、刷盘承诺和最终释放。上游采样时间不能代替整图对照。E2B 和原生 TrEnv-X 尚无同条件结果。
- **当前同栈对照。** S 保留父 RAM CoW，关闭增量 DAX 和交接。D 在 S 上增加保存时清理可回收的普通文件页。I 为完整 IDAX，开启增量 DAX、索引交接与定向归还。
- **环境与计量。** 列出主机 CPU、NUMA、存储、内核和构建版本。每 VM 1 vCPU、4 GiB，整组 12 GiB、无交换，最多四路。每图按 S、D、I 各冷启一次，锁定同一镜像和冻结图，真实执行工具，计入保存恢复和同步。核对隔离、反馈、终验及资源释放，首差停查。

### 6.2 Overall Performance · 完成同一张图要多少内存和时间？

主图并排给出整个服务组的内存峰值、内存时间积（GiB·s）和墙钟。另列并发期均值、每次新增 RAM 导出量、工具尾延迟和恢复至首反馈的时间。**当前为[单轮 BPO 工程对照](../../evaluation/test1-e2e/BPO.md)**，下表按各批原始值计算 I 相对基线的变化。

| 工作负载 | 工具数 | 峰值相对 S | 峰值相对 D | 墙钟相对 S |
| --- | ---: | ---: | ---: | ---: |
| [Maven 长构建](../../evaluation/test1-e2e/maven/batches/PVAOMcr8/ACCEPTANCE.md) | 121 | −23.64% | −21.14% | −1.53% |
| [C4 大分片、短后续](../../evaluation/test1-e2e/c4/batches/YCLoDQq2/ACCEPTANCE.md) | 17 | −14.82% | −8.18% | +1.51% |
| [Xarray 低增量](../../evaluation/test1-e2e/xarray/batches/xSmnGHDP/ACCEPTANCE.md) | 64 | −0.50% | −1.12% | −0.12% |
| [PDF.js 人工修订主干](../../evaluation/test1-e2e/pdf/batches/mUtr3E36/ACCEPTANCE.md) | 146 | −2.12% | −5.99% | −0.46% |
| [Cython 受控编译备选](../../evaluation/test1-e2e/cython/batches/d74AMQ10/ACCEPTANCE.md) | 143 | −13.03% | −11.54% | −0.01% |

原六题中 fastText 和 dbt 未完成，Cython 为额外的受控案例。PDF.js 每组 156 份反馈均按规则匹配，五个终点只有主干通过终验。[早期 C4 三图](../../evaluation/test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md)在 PaTR 首次分歧后停止，仅通过 3/9 组。单轮结果无法估计稳定加速，整组峰值差也无法直接换算成少了多少重复文件页。

### 6.3 Scalability and Density · 内存下降能否换来更多并行工作？

拟固定每台主机的 CPU、内存和反馈时限，分别在 AgentENV、S、I 上混合部署多张图，逐步加压至饱和。报告每秒按时完成且反馈一致的分支数、可持续并发度、尾延迟、超时和 OOM。单机密度与多机集群吞吐分列，[现有观测](../evaluation/README.md#并行扩展性)尚未覆盖饱和点。

### 6.4 Sensitivity Analysis and Case Studies · 哪些条件改变收益？

- **系统参数。** 拟另做两组单变量实验。改变 §4.3 的[交接软预算](../../IDAX_sandbox/src/agentenv/broker_capture.rs) `IDAX_HANDOFF_BUDGET_US`（默认 0，不限时），看保存时延与 RAM 导出量。改变[恢复预填上限](../../IDAX_sandbox/src/agentenv/broker.rs) `IDAX_RESTORE_PREFAULT_BYTES`（默认每 VM 128 KiB），看恢复时延与首次反馈。
- **负载形态。** 单独用受控样例改变同版读者数、局部改写比例、分叉深度和父缓存冷热。回到 Maven 与 Xarray 解释差异。Maven 相对 S 的 RAM 导出差约 75% 在首次保存时已经出现，需与后继共读分开。原生 AgentENV 留存与清理缓存的对照独立于 S/D。

### 6.5 Ablation Study · 共享在何时建立，代价由哪一步承担？

拟选 Maven（长构建）、C4（大文件共读）、Xarray（低增量）三张图，另做同栈消融。AgentENV 留在 §6.2 作系统对照。图 5a 单独检验发布成本，因为 S 已经原位封层。图 5b 从 S 逐步加到 I，每步对照保存时延、新增 RAM 导出量、并发期内存和整图用时。

| 技术与假设 | 拟做的对照 | 能直接判断的量 |
| --- | --- | --- |
| §4.1 原位发布省去重制成本 | 独立保存实验。保持同一写层、索引与恢复语义，对比复制本代正文后发布和原位发布。固定历史规模，改变本代写入量 | 正文复制字节、封层与发布时延、完整检查点停顿。核验父退出后进程和文件状态 |
| §4.2 缓存缺失后可重新共享 | S → M。仅增加增量按需映射，两组都不主动交接。以只改 `q` 的双分支样例检查 `p` | 重读时同版页的宿主物理帧数、写者新增私有页数、旧根和新根的读值 |
| §4.3 交接能减少继承页与重读页并存 | 在 M 上按驻留集合查找并交接，暂不开定向归还 | 同一版本同时占用普通 RAM 和封存映射的页数、后继首读时延 |
| §4.3 写入索引能减少保存时的查找 | 把按驻留集合查询换为按写入位图查询，继续关闭定向归还 | 查询访问的文件数、查询耗时、实际安装页数和写入期登记开销 |
| §4.3 替换映射后仍需归还旧页 | 在索引交接上开启定向归还，得到 I | 确认归还页数、新增 RAM 导出量、归还同步耗时和整组峰值 |

**归因边界。** 复制发布对照需另行构造。各组固定预读与空闲页报告策略，特别要排除[索引模式联动小块报告](../../idaxfs/linux/idax/standard-kvm/live-report.patch)的影响。无法单独控制时只报告组合效果。物理页诊断与无探针计时分开，以下已有证据与拟做的三图消融分列。

- **共享是否成立。** [当前双 VM 样例](../../improvements/dax-readahead/results/batched-pages.csv)的 23,055 个有来源页均同帧，复制目标各自分配。[历史 Maven 六路诊断](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md)在 D 与 I 差距最大的对齐点匹配 5,137 / 11,419 页，S、D、I 分别占 43.25、82.21、20.07 MiB。九个有效点的 S 与 I 差值中位数为 1.52 MiB。
- **查找和归还各省了什么。** [历史 C4 四次发布](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md#独立开关的效果)中，两组都关闭定向归还时，改用位图让查询合计从 49.32 降至 2.12 ms。保留位图再开启归还，新增 RAM 导出从 1,263.36 降至 481.51 MiB，交接总时延则从 66.24 增至 273.60 ms。两项技术分别影响查找成本与导出量。

### 6.6 Long-Running Workloads and Deployment · 长链和在线执行有何代价？

- **历史层回收（§4.4）。** 在多代覆盖、少量旧数据仍有效、旧兄弟与新后继共存的负载中，对比关闭自动回收与启用完整策略（Native GC、选择性压实及旧绑定清退）。按代报告触发次数、磁盘占用、搬迁字节、额外热页副本和保存停顿，另列 RAM 祖先链与整组峰值。[历史 12 代实验](../design/07-evaluation-results.md#L141-L160)中，第 12 代两轮的磁盘占用中位数分别为 387.72 和 65.74 MiB，整机内存仍未收敛。
- **在线代价。** 拆解 AgentENV 与 IDAX 的保存、恢复、首次工具反馈和每波最慢分支。若有同图在线记录，再把模型推理和等待放回关键路径，报告整图占比。当前零等待回放只衡量执行环境成本。

## 7 Related Work

围绕三个问题组织。Agent 沙箱与快照系统保存哪些状态？RAM CoW、模板和 DAX 在何时共享？分层存储如何回收旧版本？同期工作 [Shale](https://arxiv.org/abs/2612.20824) 在虚拟化层处理 DAX 写时复制与封层。本文重点说明标准 KVM 上的 guest 文件页交接、跨根重读与保留共享的压实策略。

## 8 Conclusion

回到图 1。只要两个检查点仍指向同一版分片，三路读者即使失去父缓存，也可以重新建立共享。最后用 C4 收束内存与时间的取舍，峰值比保留缓存的对照低 14.82%，完成整张图却多用 2.58 秒。部署密度还需通过饱和负载验证。

---

## 投稿与写作备忘

- [HPDC ’27 官方 CFP](https://hpdc.sci.utah.edu/2027/calls-cfp.html) 列出的摘要注册截止日为 2027 年 1 月 11 日，全文截止日为 1 月 18 日，均按 AoE 计。
- **投稿格式**　ACM `sigconf` PDF，正文最多 11 页，参考文献另计。按 Regular 拟题，题名末行标类型，首页以注册编号代替作者，正文和链接双盲。标题、摘要、引言须在前两页内，引言明确写出 **Relevance to HPDC Community**。上面六项采用 CFP 建议的引言组织方式。
- **建议篇幅**　前两页留给标题至引言，背景和概览共 2 页，设计与实现 2.75 页，评测 3.5 页，相关工作和结论 0.75 页。参考文献后可另附至多 2 页匿名 Artifact Description，列环境、输入限制与复算入口。
- **写法参考**　[Zhao 等，RASK，FAST ’26](https://www.usenix.org/conference/fast26/presentation/zhao) 的 §2.2 量化瓶颈，§4 先走读架构再对应挑战给出解法，§7.5 逐步加入技术并拆解成本。[Phung 等，HPDC ’24](https://ccl.cse.nd.edu/research/papers/function-context-hpdc-2024.pdf#page=9) 按复用层次对照并用表 5 拆解成本。[Mainas 等，F3，HPDC ’25](https://dse.in.tum.de/wp-content/uploads/2025/06/F3-HPDC-2025.pdf#page=8) 的 §5 区分端到端、微基准与基于轨迹的扩展性分析。
