# IncrementalDAX（IDAX）技术文档

IncrementalDAX 在保留 VM 隔离和 ext4 文件语义的同时，让多个沙箱共享基础镜像和后续 checkpoint 封存的只读页。每个沙箱的写入进入自己的私有层。

查看[评测资料索引](evaluation/README.md)、[最新四路实验](evaluation/results/FAIR-RESULTS.md)和[下一阶段优化计划](direction/next_step.md)。复现实验见[运行步骤](../evaluation/README.md)，代码结构和接口见[实现指南](implementation/README.md)。

---

## 一分钟理解 IncrementalDAX

在代码修复、自动化测试与强化学习（RL）树搜索（如 GRPO、BPO、TVCache）中，宿主机经常需要围绕同一个代码仓库并发运行多个沙箱，并频繁执行 **`checkpoint → fork（分支派生）→ restore（快速恢复）`**。现有方案在这里陷入了两难：

- **块设备写时复制方案（如 AgentENV + OverlayBD）**：支持灵活读写与多代增量快照，但每个 VM 都有独立的 guest 页缓存。即使宿主机关闭页缓存（`O_DIRECT`），7 个并发沙箱读同一份代码库和依赖，宿主机内存中仍会存下 **7 份完全相同的只读文件页**。
- **静态直通共享方案（如 TrEnv-X 的基础只读 virtio-pmem DAX）**：能让多个 VM 共享基础镜像的同一份宿主物理页，但它面向预先构建的静态只读镜像。沙箱运行中安装的依赖、生成的编译产物和修改后的代码落在私有块设备中，无法在 checkpoint 后自然晋升为后续分支可继续共享的只读层；若强行离线打包重做镜像，不仅耗时数秒，还会丢失运行中的进程与内存状态。

**IncrementalDAX 的核心洞见**：**Checkpoint 时刻本身就是存储层的“不可变封层边界”**。当沙箱执行 checkpoint 时，当前私有写层不再被修改，IDAX 在原位将其零拷贝封存为不可变只读来源，以写时复制（CoW）方式增量更新 `4 KiB` 只读块索引，并将父沙箱中洁净的驻留文件页交接为只读来源映射、归还释放出的 guest RAM。这样，无论是基础镜像还是历次 checkpoint 新产生的热点文件，都能被后续派生的全部子沙箱共享同一份宿主机物理页，而任何新写入仍透明地隔离在各沙箱自己的 `ext4` 私有层中。

---

## 文档整体结构与阅读路径

```text
docs/
├── README.md                                  # 本页：项目总览、核心收益速览与阅读导航
├── evaluation/                                # 四路 Agent Rollout 的实测数据、计量口径与任务选择
├── direction/next_step.md                     # 下一阶段的优化顺序、实验与验收
├── vs-agentenv/                               # ★【论文写作与全栈对比专刊】相对原版 AgentENV 的逐层设计与流程详解
│   ├── README.md                              # 总览：六层差异速查表、主要机制 vs 次要优化分界原则
│   ├── 01-architecture-diff.md                # 1. 自顶向下全栈架构对比（两张完整架构图 + 六层 Diff + 内存布局）
│   ├── 02-lifecycle-flows.md                  # 2. 全生命周期端到端流程图对比（Start / Read / Write / Fork / GC）
│   ├── 03-primary-mechanisms.md               # 3. 四大主要核心机制详述（论文 §3 System Design 主体）
│   ├── 04-secondary-optimizations-and-tradeoffs.md # 4. 四项次要工程优化、4 项实证否决方案与设计权衡（论文 §4 & §6）
│   └── 05-paper-writing-blueprint.md          # 5. 论文 §1–§6 写作蓝图、审稿人拷问应答与全量实验证据索引
├── design/                                    # 【第一部分】系统设计（论文式结构，由浅入深）
│   ├── README.md                              # 设计部分导读与逻辑主线
│   ├── 00-story-and-key-ideas.md              # ★ 核心思路全景（观察 → 核心思想 → 三大机制挑战与解法 → 权衡与边界 → 实验结果）
│   ├── 01-motivation.md                       # 1. 研究背景、动机实验（Exp1–Exp3）与核心 Insight
│   ├── 02-challenges-and-architecture.md      # 2. 核心挑战、设计原则、整体架构与演进脉络
│   ├── 03-core-mechanisms.md                  # 3. 主要技术点、核心数据结构与迭代优化（Round 1–3 / M1.5）
│   ├── 04-tradeoffs-and-limitations.md        # 4. 设计取舍（Tradeoffs）、系统局限与未来方向
│   ├── 05-implementation-overview.md          # 5. 两阶段实现介绍：独立文件系统（idaxfs）与 AgentENV/Firecracker 移植（IDAX_sandbox）
│   ├── 06-evaluation-methodology.md           # 6. 实验设计：评估问题、工作负载、RL 策略与精确测量口径
│   └── 07-evaluation-results.md               # 7. 实验结果与深入分析（Firecracker E1–E4 + 独立 idaxfs 完整矩阵与微基准）
├── implementation/                            # 【第二部分】代码实现、接口手册与实验开发指南
│   ├── README.md                              # 代码实现导读与 Git 提交演进里程碑索引
│   ├── 01-codebase-guide.md                   # 1. 项目代码目录、模块职责与核心数据结构映射
│   ├── 02-interfaces-and-protocols.md         # 2. 全栈接口与协议手册（ioctl / MMIO / QMP / Unix Socket / VSOCK / 环境变量）
│   ├── 03-build-and-environment.md            # 3. 环境前提、两套代码栈编译步骤与仓库发布规范
│   ├── 04-testing-and-verification.md         # 4. 测试与验证体系（单元测试、KASAN/KCSAN、P0–P4 铁证与故障注入）
│   └── 05-extending-experiments.md            # 5. 实验复现与新实验接入指南（扩展新脚本、新工作负载与新消融开关）
└── sandbox/                                   # 历史归档：Milestone 1 执行计划原件（供论文报告交叉引用）
    └── idax_firecracker_agentenv_m1_plan.md
```

### 按角色推荐阅读路径

- **准备写论文 / 自顶向下与原版 AgentENV 逐层对齐（强烈推荐）**：
  按顺序通读 [vs-agentenv/](vs-agentenv/README.md) 全部 5 篇（架构对比 → 全生命周期流程图 → 四大主要机制 → 次要工程优化与权衡 → 论文 §1–§6 写作蓝图与证据总表）。
- **初次接触项目 / 10 分钟抓住核心挑战、解法与四路结果**：
  [★ 核心思路全景（RASK 论文式导读）](design/00-story-and-key-ideas.md) → [四路实测](evaluation/results/FAIR-RESULTS.md) → [历史实验结果](design/07-evaluation-results.md)
- **深入理解系统设计与论文写作素材**：
  按顺序通读 [design/](design/README.md) 全部 7 章（从动机到局限，完整对应论文的 Motivation → Design → Implementation → Evaluation）。
- **接手代码开发 / 编译运行 / 接入新实验**：
  先读 [5. 两阶段实现介绍](design/05-implementation-overview.md) 建立映射关系，再进入 [implementation/](implementation/README.md) 的 5 篇实操文档，重点查阅 [接口与协议手册](implementation/02-interfaces-and-protocols.md) 与 [新实验接入指南](implementation/05-extending-experiments.md)。

---

## 四路 Agent Rollout

2026-12-15 的[四组实测](evaluation/results/FAIR-RESULTS.md)覆盖九张冻结图。九个场景中，完整 IDAX 相对锁定版 AgentENV 的宿主峰值内存、内存积分和墙钟节省率中位数分别为 30.5%、31.1% 和 15.4%，其中 9 个场景的平均墙钟缩短。在六个有快照的场景中，完整 IDAX 相对 Static-DAX 的三项节省率中位数分别为 +1.2%、-0.1%、-0.7%。 负值表示开销增加。参见[执行计划和验收](../evaluation/ablation/README.md)。

## 历史同栈与文件系统实验

下表列出沙箱移植版 `IDAX_sandbox/` 与文件系统原型 `idaxfs/` 的阶段实验。表中的同栈 OverlayBD 沿用当时的直接 I/O 与持久化设置。当前[统一评测](../evaluation/README.md)默认对比上游 AgentENV 和完整 IDAX，配置与历史批次分开记录。

| 平台与实验批次 | 代表场景与规模 | 物理 PFN 并集节省 | 文件缓存并集节省 | 快照 / 恢复表现 | 工具 CPU 变化 | 详细分析 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **Firecracker + AgentENV**（历史 `rust_broker` + VSOCK 共享预算 B1-vsock） | Xarray / Sphinx / Prettier + 独立 `late`（4 并发、7 分支）+ 12 代活链（B3） | **−17.9% 至 −35.7%**（移除 4 个 Python 进程，3 组较 Python 净降 1.6%–5.7%） | **−46.1% 至 −67.8%** | `start` **−8.1% 至 −19.1%**；`snapshot` **−20.1% 至 −47.7%**；**Xarray `early` 追平反超（−0.04% / −1.37%），Sphinx/Prettier `early` 缩至 +13.9%–14.8%**；**Xarray/Sphinx `late` 全反超（−1.1% 至 −29.4%）** | **−0.6% 至 +1.5%**（基本持平） | [B1–B3 详表](design/07-evaluation-results.md) |
| **Firecracker + AgentENV**（`fork_compact` F1–F4） | Xarray / Sphinx / Prettier（4 并发、7 分支）+ 12 代活链 + 300 代压测 | **−17.4% 至 −36.8%**（12 代活链 native 磁盘 **−83.0%**、正文 PFN **−77.9%**） | **−46.1% 至 −68.0%** | `snapshot` **−11.9% 至 −49.2%**；独立 `late fork` **−10.3%**；F3 选择性合并热页重复 **0 vs 64 MiB** | **−0.6% 至 +0.6%**（基本持平） | [F1–F4 详表](design/07-evaluation-results.md) |
| **Firecracker + AgentENV**（论文评估 E1–E4 基线） | Xarray / Sphinx / Prettier（3 轮）+ 1/4/7 并发扩展（E2） | E1 **−15.6% 至 −35.8%**；E2 边际内存 **−28.7% 至 −32.9%** | E1 **−46.5% 至 −67.9%**；E2 7 并发 **−72.7%** | E1 `snapshot` **−8.2% 至 −43.6%**；E4 显式 `zeroed` 使 RAM 增量 **−71.7%** | **−0.3% 至 +1.0%** | [E1–E4 详表](design/07-evaluation-results.md) |
| **独立 `idaxfs`（Round 3 当前实现）** | Sphinx/GRPO、Xarray/GRPO、Xarray/BPO（7 轨迹） | **−21.7% 至 −43.0%** | **−66.9% 至 −79.7%** | Xarray/BPO 交接 **26.39 ms（−73.1%）**，完整保存 `0.92×`，平均 restore `0.73×` | **+2.8% 至 +15.6%** | [Round 3 详表](design/07-evaluation-results.md) |
| **独立 `idaxfs`（完整 18 场景矩阵）** | 3 仓库 × GRPO/BPO/TVCache × 4/7 轨迹 | **−11.0% 至 −42.9%** | **−51.1% 至 −79.7%** | 12 分支场景平均 restore **−13.5% 至 −35.9%**；完整保存 `0.90–1.09×` | **+2.0% 至 +15.9%** | [18 场景矩阵](design/07-evaluation-results.md) |

> **阅读提示**：不同平台的硬件锁定频率（2.0 GHz vs 2.8 GHz）、单 VM 内存规格（2 GiB vs 3 GiB）以及 VMM 快照链路（Firecracker 增量 LSMT RAM + 显式 ZERO vs QEMU 全量快照）存在差异，因此两组数据分别呈现、不跨平台混合比较。

---

## 仓库目录速查

| 仓库目录 | 定位与核心内容 |
| :--- | :--- |
| [idaxfs/](../idaxfs/README.md) | 独立文件系统实现：Guest `ext4`/IDAX 内核补丁、Host KVM 扩展、QEMU 设备、Rust 存储服务、单测与 18 场景性能框架 |
| [IDAX_sandbox/](../IDAX_sandbox/README.md) | AgentENV + Firecracker 沙箱移植版：Platform-MMIO 设备、显式 ZERO RAM 导出、Guest Helper、上游与集成构建 |
| [moti/](../moti/README.md) | 研究动机实验（Exp1 单应用、Exp2 多轮 C/R、Exp3 RL 分叉）、固定 Agent 轨迹与基线结果摘要 |
| [evaluation/](../evaluation/README.md) | 任务采样、前缀编译、配对回放与审计 |
| [docs/](README.md) | 本技术文档目录 |
