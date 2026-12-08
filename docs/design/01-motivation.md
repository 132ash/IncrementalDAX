# 第 1 章：研究背景与动机（Motivation）

> **一句话理解本章**：在运行多个同源有状态 Agent 沙箱时，传统块设备方案会导致宿主机物理内存中存下 $N$ 份完全相同的只读文件缓存，而静态直通共享（DAX）又无法让沙箱运行中产生的新写入融入共享层。本章通过三组系统性动机实验（Exp1–Exp3）量化这一矛盾，引出 IncrementalDAX 的核心洞见。

---

## 1.1 有状态 Agent 沙箱的工作负载特征

近年来，大语言模型驱动的软件工程 Agent（如代码修复、自动化测试、多步探索、强化学习轨迹采样与树搜索）已成为典型的云端有状态工作负载。与传统无状态 Serverless 函数不同，Agent 沙箱在执行过程中同时呈现出四个相互制约的系统特征：

1. **强虚拟机隔离（VM Isolation）**：Agent 会在沙箱内执行任意不可信的 shell 命令、包安装、编译与测试脚本。容器共享宿主机内核无法满足多租户强隔离，因此主流平台（如 AgentENV、E2B、Firecracker 微虚拟机方案）均为每个 rollout 分配独立的轻量级 VM 与内核。
2. **高度重复的只读文件访问**：围绕同一代码仓库（如 Xarray、Sphinx、Prettier）并发运行的多个沙箱，会反复读取完全相同的源码树、语言运行时（Python/Node）、第三方依赖库和历史构建产物。对真实代码修复轨迹的统计显示，显式文件读写与 shell 文件查看操作占比超过 **58%**，且测试/构建工具内部还隐藏着更密集的文件 I/O。
3. **频繁的增量写入与分支派生（Checkpoint → Fork → Restore）**：在强化学习（RL）训练与测试时扩展（Test-Time Scaling）场景下，系统常按三种调度模式运行多条 rollout（每任务常见 4–32 条轨迹）：
   - **GRPO（独立并发）**：从同一基础环境同时启动多条独立沙箱，各自从头执行。
   - **BPO（主干先探、分支并发）**：先在主干沙箱探索并保存中间 checkpoint（如问题定位完成点 S1、候选补丁验证点 S2），再从这些切点并行 fork 出多个子沙箱继续探索。
   - **TVCache（公共前缀树复用）**：沿轨迹最长公共前缀动态执行，在真正发生分歧处 checkpoint 并分叉。
   在这些模式下，父沙箱在 checkpoint 前新安装的依赖、生成的缓存或修改后的代码，会成为后续所有子分支的**共享只读热点输入**。
4. **对内存密度与恢复时延双重敏感**：单机物理内存直接决定并发沙箱密度（进而决定 RL 采样吞吐），而 checkpoint/fork 就绪时延与冷文件访问延迟直接影响探索关键路径。

---

## 1.2 现有两类主流方案为何顾此失彼？

在虚拟机沙箱存储领域，现有架构主要沿两条技术路线演进：**按需分层块设备（以 AgentENV + OverlayBD 为代表）**与**静态直接映射 DAX（以 TrEnv-X 为代表）**。两者都无法同时满足“高并发内存共享”与“多代增量演化”。

```text
【路线 A：块设备 CoW（AgentENV / OverlayBD）】
  VM 1: Guest FS → Guest Page Cache (副本 1) ──┐
  VM 2: Guest FS → Guest Page Cache (副本 2) ──┼─▶ virtio-blk → ublk (O_DIRECT) → OverlayBD 多层镜像
  VM N: Guest FS → Guest Page Cache (副本 N) ──┘
  ✗ O_DIRECT 只消除“宿主机 + 客户机”双重缓存，无法消除 N 个 VM 之间的 N 份重复缓存！

【路线 B：静态只读 DAX（TrEnv-X 基础层）】
  VM 1..N: 只读基础层 ──▶ virtio-pmem DAX ──▶ 宿主机 1 份物理页（✓ 跨 VM 共享）
           运行期写入 ──▶ 私有 virtio-blk ──▶ 各 VM 独立 Guest Page Cache（✗ 无法增量共享）
  ✗ 静态只读镜像需离线预先制作；若在 checkpoint 时强行 tar + mkfs.ext4 打包重做模板，
    既产生数秒级数据拷贝开销，又会丢失父 VM 运行中的进程与内存状态！
```

### 路线 A：AgentENV（Firecracker + OverlayBD/ublk）的困境
- **机制**：通过 `virtio-blk → ublk → OverlayBD` 提供分层写时复制块存储；支持 `ioEngine=2`（宿主机 `O_DIRECT` 读取本地只读 lower 层）和 `virtio-balloon` 空闲页报告；支持包含内存与磁盘层的增量快照与分支恢复。
- **根本局限**：
  1. **跨 VM 页缓存重复**：即使 `O_DIRECT` 把宿主机侧文件缓存压到极低，每个 VM 仍必须在各自的私有 guest RAM 中维护一份完整的 guest page cache。对于父沙箱在 fork 前尚未读过的“冷文件”，一旦 $N$ 个子沙箱在 fork 后并发读取，宿主机内存中立刻膨胀出 $N$ 份一模一样的物理页。
  2. **内存与时延的两难陷阱（Drop vs Preserve Cache）**：若在 checkpoint 前清掉 guest 页缓存（`drop_caches`）以缩小内存快照，后续回合与子沙箱会遭遇严重的冷读惩罚；若保留页缓存，则快照体积和跨 VM 内存占用居高不下。

### 路线 B：TrEnv-X（定制 Cloud Hypervisor + `virtio-pmem` DAX）的困境
- **机制**：将只读基础镜像预先转换为 `ext4` 文件，通过 `/dev/pmem0`（`dax=always`）直接映射进多个 VM 的物理地址空间，配合 OverlayFS 将可写层放在独立的 `virtio-blk` 上。
- **根本局限**：
  1. **静态只读无法吸收运行期写入**：基础镜像外的任何新写入（补丁、构建产物、新依赖）均落在私有块设备中，无法随 checkpoint 自然晋升为共享 DAX 层。
  2. **离线重打包破坏进程状态连续性**：在动机实验 Exp3 中，即便用脚本在 checkpoint 时对 OverlayFS upper 执行 `tar` 归档 + `mkfs.ext4` 生成新的只读 DAX 层 + 启动干净的 staging VM 模板来模拟“增量 DAX”，也付出了**每次约 3 秒的数据拷贝与模板重建开销**，并且**彻底丢失了原 VM 中正在运行的进程和内存状态**。
  3. **与共享内存模板的 balloon 冲突**：Cloud Hypervisor 的 `free_page_reporting` 会对文件映射的 `memory-ranges` 执行 `FALLOC_FL_PUNCH_HOLE`，直接破坏父子 VM 共享的模板内存文件，因此 TrEnv-X 不得不关闭 balloon，导致已释放的 guest 匿名页滞留为宿主机 `Private_Dirty` 内存。

---

## 1.3 动机实验量化证据（Moti Exp1–Exp3）

为了把上述定性矛盾转化为精确的系统量化依据，项目在立项阶段设计并运行了三组递进的动机实验（实验脚本见 [moti/experiments/](../../moti/experiments/README.md)，结果汇总见 [moti/results/](../../moti/results/README.md)），统一配置每沙箱 `2 vCPU / 4096 MiB`。

### 实验 1（Exp1）：单应用冷启动与页缓存开销（Prettier #14400）
- **设计**：回放 26 条真实 shell 工具动作，动作前清空 guest 页缓存，对比 AgentENV（Direct I/O `ioEngine=2`）与 TrEnv-X（DAX 基础镜像）。
- **核心发现**：
  - **26 条动作总墙钟时间**：AgentENV `2414.5 ms` vs TrEnv-X `1376.2 ms`（DAX 降低 **43.0%**，减少 `1038.3 ms`）。
  - **延迟高度集中在首次冷加载**：动作 023（首次启动 Node 并 `require("/testbed")`）在 AgentENV 耗时 `1243.0 ms`，在 TrEnv-X 仅 `500.1 ms`（单步差距 `742.9 ms` 占总差距的 **71.5%**）。
  - **页故障与 guest 内存拆解**：整个过程中 AgentENV 发生 `417` 次 `pgmajfault`、`75,620` 页块读入，而 TrEnv-X 仅 `8` 次 `pgmajfault`（**52× 更少**）；在动作 023 峰值处，AgentENV guest 已用内存比 TrEnv-X 多 **`135.7 MiB`**（`347.2` vs `211.5 MiB`），其中 guest 页缓存差异高达 **`103.9 MiB`**（`127.5` vs `23.7 MiB`，占已用内存差的 **76.6%**）。
  - **宿主机双重缓存验证**：未开 `O_DIRECT`（`ioEngine=0`）时，AgentENV 容器 cgroup 内存峰值冲高至 `5902.2 MiB`（含 `5405.5 MiB` 宿主机文件缓存）；开启 `O_DIRECT`（`ioEngine=2`）后降至 `597.7 MiB`，证明 `O_DIRECT` 确能消除宿主机侧重复缓存，但无法触及 guest 内部的 `167.4 MiB` 峰值页缓存。

### 实验 2（Exp2）：多轮状态保存中的“清缓存 vs 留缓存”两难（Prettier #6604）
- **设计**：4 轮 × 8 条动作 = 32 条有状态工具调用，每轮末尾保存 checkpoint 并从中恢复，对比三种配置：① AgentENV 保留缓存（`preserve`）、② AgentENV 保存前清空缓存（`drop`）、③ TrEnv-X（基础 DAX + 保存前清缓存）。

| 配置 | 第 1 轮 (ms) | 第 2 轮 (ms) | 第 3 轮 (ms) | 第 4 轮 (ms) | 32 动作总墙钟 (ms) | 相对 preserve | 恢复后 guest 页缓存 R1/R2/R3/R4 (MiB) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| **AgentENV preserve** | 4909.5 | 1572.7 | 2576.8 | 3071.3 | **12130.3** | 基准 | 28.8 / 223.5 / 234.8 / 239.4 |
| **AgentENV drop** | 5570.0 | 4574.4 | 6553.9 | 5410.1 | **22108.4** | **+82.3%** | 28.7 / 58.0 / 42.4 / 45.7 |
| **TrEnv-X (drop+DAX)** | 1559.7 | 1400.5 | 2460.4 | 2500.3 | **7920.9** | **−34.7%** | 9.6 / 4.0 / 4.0 / 4.0 |

- **核心发现**：
  - 在纯块设备架构下，试图通过 `drop_caches` 削减每轮约 `170–195 MiB` 的 guest 页缓存，会导致动作总执行时间暴增 **+82.3%**（多耗近 `10 秒`）。
  - DAX 打破了这一权衡：它让每轮恢复后的 guest 页缓存稳定在 **`4.0 MiB`**，同时动作墙钟反而比保留热缓存的 AgentENV 快 **34.7%**。但代价也同样暴露：TrEnv-X 每轮重建模板需额外耗时 **`2929–3075 ms`**，且历史写入仍停留在私有块设备中。

### 实验 3（Exp3）：7 分支 RL 分叉与跨 VM 物理文件缓存膨胀（三仓库 × 三策略）
- **设计**：在 **Prettier #6604、Sphinx #7590、Xarray #6992** 三个真实代码修复任务上，按 **GRPO、BPO、TVCache** 三种 RL 调度策略回放 7 条模型采样轨迹（1 主干 + 3 early + 3 late）。为验证理论共享上界，在 TrEnv-X 中加入实验性的 `checkpoint_dax.py`（通过 `tar + mkfs.ext4` 离线封存 upper 层并构建新模板），并精确采集宿主机去重后的**物理文件内容内存**（guest 文件 LRU 映射到 host PFN 去重 + 只读 DAX 映射 PSS）。

| 调度策略 | 仓库任务 | AgentENV 物理文件缓存峰值 (MiB) | TrEnv-X（增量 DAX 上界）峰值 (MiB) | 物理文件缓存降幅 | 节省占 AgentENV VMM PSS 峰值比 | 工具总墙钟 AENV / TrEnv-X (s) |
| :--- | :--- | ---: | ---: | ---: | ---: | :---: |
| **GRPO**（7 独立 VM） | Prettier #6604 | 1597.7 | 432.1 | **−73.0%** | 15.2% | 71.91 / 60.99 |
| **GRPO**（7 独立 VM） | Xarray #6992 | 2554.4 | 731.5 | **−71.4%** | 21.4% | 280.33 / 224.57 |
| **GRPO**（7 独立 VM） | Sphinx #7590 | 1035.3 | 452.7 | **−56.3%** | 9.0% | 65.53 / 43.93 |
| **BPO**（2 切点 6 fork） | Prettier #6604 | 579.5 | 411.6 | **−29.0%** | 5.4% | 43.99 / 44.35 |
| **BPO**（2 切点 6 fork） | Xarray #6992 | 1126.6 | 442.6 | **−60.7%** | 17.6% | 130.48 / 115.72 |
| **BPO**（2 切点 6 fork） | Sphinx #7590 | 348.8 | 198.1 | **−43.2%** | 6.1% | 30.28 / 27.14 |
| **TVCache**（前缀树复用） | Prettier #6604 | 800.9 | 384.7 | **−52.0%** | 13.0% | 37.98 / 40.80 |
| **TVCache**（前缀树复用） | Xarray #6992 | 1144.9 | 440.8 | **−61.5%** | 18.5% | 124.79 / 116.27 |
| **TVCache**（前缀树复用） | Sphinx #7590 | 364.6 | 198.3 | **−45.6%** | 6.2% | 31.84 / 28.79 |

- **四个关键量化结论**：
  1. **多沙箱并发时，文件缓存重复是宿主机内存的核心浪费源**：GRPO 下 7 个沙箱重复占用 **56.3%–73.0%** 的物理文件内存（仅 Xarray 一项就多消耗 **`1.84 GiB`**）；即便在 BPO 和 TVCache 下借助内存快照 CoW 共享了父沙箱热页，fork 后各子分支读取的新增/未预热文件仍导致 **29.0%–61.5%** 的物理文件内存冗余（以 Xarray BPO 为例，主干结束时 AgentENV 文件内存仅 `368.4 MiB`，6 个子分支运行后暴涨至 **`1126.6 MiB`**，而增量 DAX 仅从 `310.6` 升至 `442.6 MiB`）。
  2. **增量封层（Checkpoint-DAX）带来显著额外收益**：相比仅共享基础镜像的静态 DAX，将中间 checkpoint 的写入层封存为可共享 DAX 层后，在 Xarray BPO / TVCache 上进一步削减 **`119.7 MiB`** / **`113.9 MiB`** 文件内存，在 Sphinx BPO 上进一步削减 **`67.5 MiB`**。
  3. **只靠 DAX 不够，必须配合安全的空闲页回收**：在内存归因诊断（[memory-diagnosis.md](../../moti/results/exp3-RL-fork/memory-diagnosis.md)）中发现，由于 TrEnv-X 关闭了 balloon，其 7 个 VM 即使文件内存低 `206.6 MiB`、guest 逻辑已用低 `1155.2 MiB`，宿主机总 VMM PSS 反而因 `Private_Dirty` 匿名页滞留比开启 balloon 的 AgentENV 高出 **`1563.3 MiB`**。这直接指明：**新系统必须同时实现增量文件页共享与安全的 guest 空闲页回收（且不能破坏共享内存快照语义）**。
  4. **TrEnv-X 的离线打包无法用于生产**：离线 `tar + mkfs.ext4` 既慢又破坏运行期进程状态，必须从底层设计原生的增量封层与映射交接机制。

---

## 1.4 核心 Insight：将 Checkpoint 封层边界转化为增量共享边界

综合上述三组实验，IncrementalDAX 确立了贯穿整个系统设计的核心洞见：

> **有状态 Agent 沙箱的每一次 Checkpoint，天然定义了一个存储层的不可变边界（Immutability Boundary）——在此之前的所有私有写入均已落盘并封存为只读层。如果系统能够在 Checkpoint 时原位、零拷贝地将私有写层封存为宿主机不可变只读来源，并将可共享的文件块映射与洁净驻留页平滑交接至只读直接映射路径，同时通过安全的空闲页回收与显式零覆盖释放旧 guest RAM，那么沙箱就能同时获得“块设备的完整读写与进程快照能力”以及“跨多代分支的 DAX 级物理内存共享”。**

下一章将详细拆解把这一洞见落地的五大系统挑战，以及 IncrementalDAX 的整体分层架构。

---

> **上一篇**：[设计部分导读](README.md) · **下一篇**：[第 2 章：核心挑战与系统整体架构](02-challenges-and-architecture.md)
