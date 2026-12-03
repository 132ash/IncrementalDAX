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
| [idaxfs/](idaxfs/README.md) | 文件系统实现、Linux/QEMU 补丁、测试与性能实验 |
| [moti/](moti/README.md) | 研究动机实验、固定工作负载与结果摘要 |
| [baselines/](baselines/README.md) | AgentENV、TrEnv-X 基线子模块及配套依赖 |
| [docs/idaxfs/](docs/idaxfs/README.md) | IDAX 架构、技术实现、性能、取舍与构建说明 |
| [docs/moti/](docs/moti/README.md) | 动机分析、基线部署、工作负载与实验设计 |

Git 根位于本目录。实验代码从自身位置解析项目路径；命令可从下文指定的目录执行。
Rust crate 名称和 QEMU 设备名称仍为 `incremental-dax`，源码目录为 `idaxfs/`。

## 获取与构建

```bash
git clone https://github.com/132ash/IncrementalDAX.git
cd IncrementalDAX
git submodule update --init baselines/AgentENV
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py
```

AgentENV 固定到远端已有提交，IDAX 的存储改动通过仓库内的
[依赖补丁](idaxfs/dependencies/README.md)应用。运行 TrEnv-X 动机实验时再执行
`git submodule update --init baselines/TrEnv-X`，并按[部署说明](docs/moti/deployment/trenvx-baseline.md)准备运行环境。

构建需要 Linux x86_64、KVM/ublk、编译工具链和 Rust 1.94.0。
内核、QEMU 和实验磁盘的完整步骤见[构建指南](docs/idaxfs/BUILD.md)。
构建命令在 `idaxfs/` 下执行，生成物存入其 `build/`、`target/` 和 `runtime/`。
移动目录前的内核构建缓存及固定测量副本保留作本地记录；新构建和新测量按新路径重新生成。

## 实验与结果

最新 IDAX / OverlayBD 比较覆盖 Prettier、Sphinx、Xarray，采用 GRPO、BPO、
TVCache 策略及 4 / 7 条 rollout，共 18 个场景。总物理内存下降
**11.0%–42.9%**；12 个分支场景的平均 restore 时延下降 **13.5%–35.9%**。
工具 CPU 增加 **2.0%–15.9%**，完整保存耗时为 OverlayBD 的 **0.90–1.09 倍**。

- [总体性能与机制结果](docs/idaxfs/PERFORMANCE.md)
- [完整结果与计时边界](idaxfs/performance/RESULTS.md)
- [Agent 轨迹和策略](idaxfs/performance/WORKLOADS.md)
- [复现步骤](idaxfs/performance/TESTING.md)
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

远端开发入口为 `main`。Git 保存源码、补丁、测试输入、文档、图表与小型汇总；
详细测量、磁盘镜像、构建产物和本地凭据不进入提交历史。
规则见[仓库发布说明](docs/idaxfs/REPOSITORY.md)。
