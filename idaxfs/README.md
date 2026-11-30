# Incremental DAX

IDAX 面向反复 checkpoint 和分支执行的 Agent sandbox，让多个 VM 直接映射同一份不可变文件页。基础镜像和后续封存修改都能共享；各 VM 的新修改进入自己的普通文件缓存与写层。

当前 native 实现复用 ext4 文件语义、Linux 私有页/写回和 OverlayBD 原生持久层。IDAX 提供预生成来源清单、按需共享映射、原位封层后的来源更新，以及完整 VM 保存恢复。普通 checkpoint 保留父 VM 热缓存，实际分支时再进行驻留页交接。

| 入口 | 内容 |
| --- | --- |
| [项目文档](docs/README.md) | 架构、访问、清单、checkpoint、内存、构建与验证 |
| [最新 checkpoint 结果](improvement/20261129-checkpoint-latency/RESULTS.md) | C1 普通 checkpoint、fanout、读写回归及未达验收项 |
| [性能基线](performance/RESULTS.md) | 此前内存与启动优化的 IDAX/OverlayBD 逐项结果 |
| [动机与差距](docs/ideas.md) | moti 目标、已实现机制与剩余工作 |
| [后续实验](performance/PLAN.md) | 最新对照补测和增量共享贡献验证 |
| [优化阶段](improvement/README.md) | 普通 checkpoint、最终 fanout 与运行期准备的实施记录 |
| [设计演进](docs/CHANGES.md) | 从池路线到当前 native 的设计依据 |
| [实验数据](performance/data/README.md) | 最终及最近轮正交对比的精简测量 |

```text
src/                  Rust 存储、索引及 native 服务
linux/idax/           guest 共享范围、文件缓存接口和设备页
linux/patches/        内核/ext4/QEMU 接入补丁
linux/qemu/           来源设备、清单、checkpoint 与 VM 恢复控制
linux/host-kvm/       来源缺页支持与测量宿主构建
linux/env/            guest 内核和运行环境构建
tests/                Rust、Python 与 guest 功能检查
benchmarks/           底层负载、支持代码和对照补丁
docs/                 当前设计、构建、验证及动机评估
performance/          测试脚本、实验设置、结果、计划和原始数据
```

在本目录执行：

```bash
source env.sh
cargo build --release --features ublk --bins
python3 -m unittest discover -s tests/unit -v
python3 -m unittest discover -s performance/scripts/tests -v
```

完整步骤见[构建说明](docs/BUILD.md)和[性能复现](performance/TESTING.md)。最新 checkpoint 主实验使用 `c0/c1/overlaybd`，命令见[阶段复现](improvement/20261129-checkpoint-latency/TESTING.md)。构建产物、临时运行盘和新实验输出分别放在 `build/`、`runtime/`、`results/`；历史数据按[数据索引](performance/data/README.md)查找。
