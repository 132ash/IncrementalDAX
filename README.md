# IncrementalDAX

IncrementalDAX 面向有状态 Agent 沙箱。在每个 rollout 保持独立 VM 的条件下，
IDAX 让基础镜像和 checkpoint 新封存的文件内容共享宿主物理页面；
写入进入各 VM 的私有层，保存后形成可继续共享的新版本。

当前实现结合 ext4 文件语义、OverlayBD 增量块存储、共享只读块索引、
Firecracker 或 QEMU 设备和 KVM 来源映射，支持文件 read/mmap、私有写入、增量 checkpoint
及完整 VM 恢复。

## 项目结构

| 目录 | 内容 |
| --- | --- |
| [docs/](docs/README.md) | [系统设计](docs/design/README.md)、[实现与构建](docs/implementation/README.md)和[评测数据](docs/evaluation/README.md) |
| [idaxfs/](idaxfs/README.md) | 独立文件系统实现、Linux/QEMU/KVM 补丁、测试与 18 场景性能实验 |
| [IDAX_sandbox/](IDAX_sandbox/README.md) | 上游 AgentENV 与完整 IDAX 的独立构建、Firecracker 集成和验证 |
| [moti/](moti/README.md) | 研究动机实验、固定工作负载与结果摘要 |
| [evaluation/](evaluation/README.md) | 真实轨迹采样、离线分叉、配对回放与审计 |

Git 根位于本目录。实验代码从自身位置解析项目路径；命令可从下文指定的目录执行。
Rust crate 名称和 QEMU 设备名称仍为 `incremental-dax`，源码目录为 `idaxfs/`；Firecracker 移植工作区为 `IDAX_sandbox/`。

## 获取与构建

```bash
git clone --branch main https://github.com/132ash/IncrementalDAX.git
cd IncrementalDAX
bash IDAX_sandbox/scripts/build.sh --flavor all
# 仅独立文件系统实验需要以下依赖
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py
```

两套构建从同一份[源码锁](IDAX_sandbox/config/sources.lock.json)独立准备。A 保留上游 OverlayBD，可配置根盘下层直接读和 DAMON。C 使用集成构建。仅替换内核的 B 暂缓测试。TrEnv-X 仅在[历史动机实验](moti/experiments/environment.md)中通过 `TRENVX_ROOT` 指定。

构建需要 Linux x86_64、KVM/ublk、编译工具链和 Rust 1.94.0。
独立 `idaxfs` 与 `IDAX_sandbox`（Firecracker + AgentENV）的完整编译步骤见[构建指南](docs/implementation/03-build-and-environment.md)。
构建命令分别在 `idaxfs/` 或仓库根目录执行，生成物存入各自的 `build/`、`target/` 和 `runtime/`。

## Agent Rollout 评测

2026-12-16 在 PDF.js 和 Cython 上完成四路搜索。见[六图结果与瓶颈分析](evaluation/branching/results/b16/README.md)、[同图 Shale 原型对照](evaluation/shale/results/s16/README.md)和[复现入口](evaluation/branching/RUNBOOK.md)。

2026-12-15 在 `cpu-15` 上对 HF 推理、C4 重分片和 Xarray 各测四路 GRPO、单切点 BPO 和离线 TVCache。四组统一开启 DAMON、页报告和根盘正文 Direct I/O，每次四路回放前逐文件确认镜像驻留 0 B。72 次回放中，288 / 288 路通过终验。

**九个场景中，完整 IDAX 相对锁定版 AgentENV 的宿主峰值内存、内存积分和墙钟节省率中位数分别为 30.5%、31.1% 和 15.4%，其中 9 个场景的平均墙钟缩短。在六个有快照的场景中，完整 IDAX 相对 Static-DAX 的三项节省率中位数分别为 +1.2%、-0.1%、-0.7%。** 负值表示开销增加。Static-DAX 与完整 IDAX 同样封层并共享只读来源，两组差值包含增量映射和主动交接的合计效果。每组两轮，结果仅作描述性比较。

- [九场景四组对照与分项](docs/evaluation/results/FAIR-RESULTS.md) · [72 次测量 CSV](docs/evaluation/results/fair-metrics.csv) · [实验步骤](evaluation/README.md#四组零驻留回放)
- [缓存与分叉审计](evaluation/ablation/README.md) · [2026-12-14 自然缓存历史实测](docs/evaluation/archive/2026-12-14/RESULTS.md)
- [EPCC 采样](evaluation/workloads/README.md#如何采样)需要 `EPCC_API_KEY`。复用冻结图与复查回执不访问模型。在实验机执行 `evaluation/run.sh report` 可重算主结果。
- [历史同栈 Firecracker 和独立文件系统实验](docs/design/07-evaluation-results.md) · [独立文件系统计时边界](idaxfs/performance/RESULTS.md)
- [动机实验](moti/experiments/README.md) · [接入新实验](docs/implementation/05-extending-experiments.md)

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
