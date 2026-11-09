# Incremental DAX

Incremental DAX 是由 ext4 文件语义、分层存储和定制 DAX 设备组成的独立文件系统。多个实例共享只读来源，修改按 4 KiB 页进入本代私有池；checkpoint 将当前池封存为新来源，父实例保持原挂载并接入下一代。

当前源码包含截至 P20 的全部优化：待用页与元数据准备、DAX 索引原位转换、批量页表更新、后台写回、常驻索引发布，以及保留映射的 durable／memory checkpoint。

本轮新增基础索引共享、按需加载与懒 mmap，完整实现、测试和结果见[索引与映射优化](improvement/20261109-index-and-mmap/README.md)。

| 入口 | 内容 |
| --- | --- |
| [文档目录](docs/README.md) | 总体架构、实现要点、构建、验证及技术细节 |
| [实验结果](performance/README.md) | 当前 P20 与 OverlayBD 的配置、读写、内存及 checkpoint 数据 |
| [后续实验](performance/NEXT_EXPERIMENTS.md) | 完整读写矩阵、多实例内存、memory checkpoint 的补测顺序 |
| [实验工具](benchmarks/README.md) | 稳定的运行、诊断与汇总入口 |

```text
src/                  Rust 存储、索引、持久化及服务
linux/idax/           guest 私有页、文件缓存、映射和写回
linux/patches/        Linux / ext4 / DAX 与 QEMU 补丁
linux/qemu/           共享设备、池绑定及 checkpoint 控制
linux/host-kvm/       保留映射的宿主封存支持
linux/env/            内核与 guest 环境构建
tests/                存储、单元、guest 与恢复测试
benchmarks/           负载、采集工具及 experiments/ 实验入口
docs/                 当前实现文档
performance/          当前实验结果、配置、证据和补测方案
```

在本目录执行：

```bash
source env.sh
cargo build --release --features ublk --bins
python3 -m unittest discover -s tests/unit -v
```

完整构建见[构建环境](docs/details/build.md)，文件系统验证见[测试方案](docs/TESTING.md)。构建产物、临时 VM 盘和新样本分别放在 `build/`、`runtime/`、`results/`。历史优化计划和原始阶段目录保存在 Git 历史，整理前版本为 `754ece0`。
