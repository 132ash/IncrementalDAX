# Incremental DAX

Incremental DAX 是一个由 ext4 文件语义、分层存储和定制 DAX 设备组成的独立文件系统。多个实例共享只读层，修改按 4 KiB 页写时复制；checkpoint 将当前写入文件原位封成新只读层，父实例继续使用原挂载，子实例从新视图独立挂载。

## 文档

| 层级 | 内容 |
| --- | --- |
| 总体 | [实现方式](docs/ARCHITECTURE.md) · [主要改动](docs/CHANGES.md) |
| 验证 | [测试方案与复现](docs/TESTING.md) · [关键结果](docs/RESULTS.md) |
| 技术细节 | [存储与索引](docs/details/storage.md) · [读写与并发](docs/details/data-path.md) · [checkpoint 与恢复](docs/details/checkpoint.md) |
| 实验细节 | [内存计量](docs/details/memory.md) · [AgentENV 基线](docs/details/agentenv.md) · [构建环境](docs/details/build.md) |
| 优化计划 | [Checkpoint、fsync 与首次触页](performance/12-checkpoint-fsync/PLAN.md) · [实现与验收](performance/12-checkpoint-fsync/RESULTS.md) |

## 代码

```text
src/                  Rust 存储核心、控制程序、OverlayBD/NBD 服务
linux/idax/           guest 分层设备、私有页、映射交接
linux/patches/        当前 Linux/ext4/DAX 和 QEMU 补丁
linux/qemu/           QEMU 设备、宿主绑定与 checkpoint 控制
linux/env/            内核、guest 根盘与运行环境
tests/               Rust、Python、真实 KVM 功能测试
benchmarks/           当前实现与 AgentENV 的性能、内存对照
performance/          优化计划、验收记录、复现工具与压缩证据
docs/                 当前实现的分级文档
```

在本目录执行：

```bash
source env.sh
cargo test --features overlaybd
python3 -m unittest discover -s tests/unit -v
bash tests/audit.sh --profiles basic kasan --output results/validation-local
```

完整构建和虚拟机依赖见[构建环境](docs/details/build.md)。构建产物、工具链缓存和运行磁盘分别保存在 `build/`、`toolchains/rust/`、`runtime/`。
