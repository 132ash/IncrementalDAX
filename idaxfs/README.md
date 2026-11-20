# Incremental DAX

Incremental DAX 让多个 VM 共享不可变文件的宿主页缓存，并在 checkpoint 后将新增内容纳入共享。目标是在降低 page cache 和总内存的同时，使读写、文件同步和 checkpoint 性能接近 OverlayBD。

当前 native 实现由 ext4 文件语义、OverlayBD 原生写层和共享来源设备组成：修改进入普通 page cache，原生写回后原位封层；checkpoint 将驻留缓存和已有文件映射交接给 sealed 来源。前三轮池模式设计与结果保存在 [历史优化](improvement/history/README.md)。

[Native 写层与恢复](improvement/20261112-overlaybd-native/README.md)已接通原位封层、普通私有页和完整 VM 恢复；[本轮映射优化](improvement/20261120-native-mapping/README.md)实现范围描述、热映射交接、暂停恢复预建、冷范围队列和宿主文件大页。

| 入口 | 内容 |
| --- | --- |
| [项目文档](docs/README.md) | 当前架构、内存与 IO 分解、演进、构建和语义验证 |
| [性能实验](performance/README.md) | 关键实验脚本、配置、逐轮数据与结果 |
| [优化目录](improvement/README.md) | 历史记录、阶段实现与验收结果 |
| [底层实验支持](benchmarks/README.md) | 工作负载、VM 支持和诊断入口 |

```text
src/                  Rust 存储、索引、持久化及服务
linux/idax/           guest 私有页、文件缓存、映射和写回
linux/patches/        Linux / ext4 / DAX 与 QEMU 补丁
linux/qemu/           共享设备、池绑定及 checkpoint 控制
linux/host-kvm/       宿主封存、来源邻页准备与文件大页实验内核
linux/env/            内核与 guest 环境构建
tests/                存储、单元、guest 与恢复测试
benchmarks/           底层负载、支持代码与诊断
docs/                 当前实现与分析
performance/          关键实验脚本、输入、数据与结果
improvement/          历史优化与下一版实施计划
```

在本目录执行：

```bash
source env.sh
cargo build --release --features ublk --bins
python3 -m unittest discover -s tests/unit -v
```

完整构建见[构建环境](docs/BUILD.md)，文件系统验证见[语义验证](docs/TESTING.md)。构建产物、临时 VM 盘和新样本分别放在 `build/`、`runtime/`、`results/`。
