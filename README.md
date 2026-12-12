# IncrementalDAX

IncrementalDAX 面向有状态 Agent 沙箱。在每个 rollout 保持独立 VM 的条件下，
IDAX 让基础镜像和 checkpoint 新封存的文件内容共享宿主物理页面；
写入进入各 VM 的私有层，保存后形成可继续共享的新版本。

当前实现结合 ext4 文件语义、OverlayBD 增量块存储、共享只读块索引、
QEMU 设备和 KVM 来源映射，支持文件 read/mmap、私有写入、增量 checkpoint
及完整 VM 恢复。

## 项目结构

| 目录 | 内容 |
| --- | --- |
| [docs/](docs/README.md) | 完整技术文档（分为 [系统设计](docs/design/README.md) 与 [代码实现与实验指南](docs/implementation/README.md) 两部分） |
| [idaxfs/](idaxfs/README.md) | 独立文件系统实现、Linux/QEMU/KVM 补丁、测试与 18 场景性能实验 |
| [IDAX_sandbox/](IDAX_sandbox/README.md) | AgentENV / Firecracker 沙箱移植版、M1/M1.5 优化与 E1–E4 论文评估 |
| [moti/](moti/README.md) | 研究动机实验、固定工作负载与结果摘要 |
| [evaluation/](evaluation/rollout/README.md) | 统一任务库与冻结轨迹回放，默认比较原版 AgentENV（A）和完整 IDAX（C） |

Git 根位于本目录。实验代码从自身位置解析项目路径；命令可从下文指定的目录执行。
Rust crate 名称和 QEMU 设备名称仍为 `incremental-dax`，源码目录为 `idaxfs/`；Firecracker 移植工作区为 `IDAX_sandbox/`。

## 获取与构建

```bash
git clone --branch sandbox https://github.com/132ash/IncrementalDAX.git
cd IncrementalDAX
bash IDAX_sandbox/scripts/build.sh --flavor all
# 仅独立文件系统实验需要以下依赖
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py
```

两套构建从同一份[源码锁](IDAX_sandbox/config/sources.lock.json)独立准备。A 保留上游 OverlayBD，可配置根盘下层直接读和 DAMON。C 使用集成构建。仅替换内核的 B 暂缓测试。TrEnv-X 仅在[历史动机实验](moti/experiments/environment.md)中通过 `TRENVX_ROOT` 指定。

构建需要 Linux x86_64、KVM/ublk、编译工具链和 Rust 1.94.0。
独立 `idaxfs` 与 `IDAX_sandbox`（Firecracker + AgentENV）的完整编译步骤见[构建指南](docs/implementation/03-build-and-environment.md)。
构建命令分别在 `idaxfs/` 或仓库根目录执行，生成物存入各自的 `build/`、`target/` 和 `runtime/`。

## 实验与结果

- **AgentENV / Firecracker 论文评估（E1–E4）与两轮闭环优化（`fork_compact` + `rust_broker`）**：
  - E1–E4 基线评估（40 组）：Xarray、Sphinx、Prettier 三仓库 4 并发七分支总物理 PFN 并集下降 **15.6%–35.8%**，文件缓存并集下降 **46.5%–67.9%**，`repository snapshot` 加快 **8.2%–43.6%**，工具 CPU 持平（−0.3% 至 +1.0%）；详见[原始论文报告](IDAX_sandbox/results/paper-eval/paper_eval_report.md)。
  - `fork_compact` 闭环优化（F1–F4）：通过 `guest-helper` VSOCK 回复缓冲与 `prepare-source-batch` 重叠，4,096 小文件交接提速 **18.48%**；通过 `NativeBlockGC` + DAX 感知选择性 Compaction，12 代活链 native 磁盘收敛 **−83.0%**、正文 PFN 收敛 **−77.9%**（较全后缀少 **1,427×** 正文复制且消除 **64 MiB** 热页重复），并支持 300 代链突破 256 槽位；详见 [`fork_compact` 报告](IDAX_sandbox/improvements/fork_compact/experiment/report.md)。
  - `rust_broker` 进程内控制器与 VSOCK 共享预算（B1–B3 / B1-vsock）：将每沙箱 Python broker 下沉至 AgentENV 进程内 Rust 模块并合并 `native-serve-hybrid --ready-fd`，叠加共享截止时间 VSOCK 重连，移除 4 并发 Python 进程并把 broker 初始化压至 **29–36 ms**：冷启动 `start` 快于 OverlayBD **8.1%–19.1%**，**Xarray `early fork` 追平并反超 OverlayBD（`820.3 vs 820.6 ms`、`793.2 vs 804.2 ms`）**，**Xarray/Sphinx `late fork` 全反超（−1.1% 至 −29.4%）**，Sphinx/Prettier `early` 差距压至 `+13.9%–14.8%`，三仓库 PFN 净降 **17.9%–35.7%**；详见[实验结果与分析](docs/design/07-evaluation-results.md)与 [`rust_broker` 报告](IDAX_sandbox/improvements/rust_broker/experiment/report.md)。
- **独立 `idaxfs`（18 场景矩阵与 Round 3 优化）**：覆盖 Prettier、Sphinx、Xarray × GRPO/BPO/TVCache × 4/7 轨迹，总物理内存下降 **11.0%–42.9%**，12 个分支场景平均 restore 下降 **13.5%–35.9%**，Round 3 将 Xarray/BPO 交接从 98.1 ms 压至 **26.4 ms（−73.1%）**。

- [实验设计与结果汇总](docs/design/07-evaluation-results.md)
- [独立文件系统完整结果与计时边界](idaxfs/performance/RESULTS.md)
- [Agent 轨迹和策略](idaxfs/performance/WORKLOADS.md)
- [实验复现与新实验接入指南](docs/implementation/05-extending-experiments.md)
- [动机实验入口](moti/experiments/README.md)

## 开发与发布

```bash
# 从仓库根目录检查路径、文档链接及待发布历史
/usr/bin/python3 idaxfs/scripts/check_layout.py
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --all-history

# 功能检查
cd idaxfs
/usr/bin/python3 -m unittest discover -s tests/unit
/usr/bin/python3 -m unittest discover -s performance/scripts/tests
```

Git 保存源码、补丁、测试输入、文档、图表与小型汇总；
详细测量、磁盘镜像、构建产物和本地凭据不进入提交历史。
规则见[仓库发布规范](docs/implementation/03-build-and-environment.md#4-仓库结构与发布规范git-1-mib-门禁)。
