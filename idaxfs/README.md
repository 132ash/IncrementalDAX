# Incremental DAX

Incremental DAX 是一个由 ext4 文件语义、分层存储和定制 DAX 设备组成的独立文件系统。多个实例共享只读层，修改按 4 KiB 页写时复制；checkpoint 将当前写入文件原位封成新只读层，父实例继续使用原挂载，子实例从新视图独立挂载。

## 文档

| 层级 | 内容 |
| --- | --- |
| 总体 | [实现方式](docs/ARCHITECTURE.md) · [主要改动](docs/CHANGES.md) |
| 验证 | [测试方案与复现](docs/TESTING.md) · [关键结果](docs/RESULTS.md) |
| 技术细节 | [存储与索引](docs/details/storage.md) · [读写与并发](docs/details/data-path.md) · [checkpoint 与恢复](docs/details/checkpoint.md) |
| 实验细节 | [内存计量](docs/details/memory.md) · [AgentENV 基线](docs/details/agentenv.md) · [构建环境](docs/details/build.md) |
| 原 RAM 路径评测 | [16：checkpoint 交接与恢复访问](performance/16-checkpoint-handoff/README.md) · [结果表格](performance/16-checkpoint-handoff/TABLES.md) · [原始证据](performance/16-checkpoint-handoff/evidence/README.md) |
| 原地封存与内存切分 | [17：映射保留与后台保存](performance/17-inplace-dax-seal/README.md) · [实现细节](performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md) · [复现](performance/17-inplace-dax-seal/docs/REPRODUCE.md) |
| 发布与同步优化 | [18：发布、写回同步与暂停控制](performance/18-checkpoint-pipeline/README.md) · [实现与改动](performance/18-checkpoint-pipeline/docs/IMPLEMENTATION.md) · [结果](performance/18-checkpoint-pipeline/docs/RESULTS.md) |
| 首次写入与目标池 | [19：首次写入与目标池准备](performance/19-write-path/README.md) · [实现与改动](performance/19-write-path/docs/IMPLEMENTATION.md) · [结果](performance/19-write-path/docs/RESULTS.md) |
| 当前写入优化 | [20：准备后的写入转换](performance/20-write-transition/README.md) · [实现与改动](performance/20-write-transition/docs/IMPLEMENTATION.md) · [结果](performance/20-write-transition/docs/RESULTS.md) |
| 完整评测基准 | [15：读写、内存与正确性](performance/15-full-evaluation/README.md) · [完整表格](performance/15-full-evaluation/TABLES.md) · [原始证据](performance/15-full-evaluation/evidence/README.md) |
| 三步优化 | [12：写回与 fsync](performance/12-checkpoint-fsync/RESULTS.md) · [13：批量交接与请求路径](performance/13-checkpoint-batching/README.md) · [14：异步 checkpoint](performance/14-async-checkpoint/README.md) |

当前 checkpoint 在应用运行时增量准备 QEMU 映射并完成 guest 登记确认，暂停时补齐尾部、封层和切换视图。恢复后的共享读缺页一次最多建立 64 页的页表映射，减少首次遍历的缺页处理次数。具体过程见 [checkpoint 与恢复](docs/details/checkpoint.md)。

第 17 轮通过 `--inplace-seal --preserve-ept` 保留应用和 KVM 两层映射；`--completion-mode memory` 在一致内存版本发布后恢复应用，由后台保存数据与持久根。后续覆盖进入 Q，快照继续读 P。实现与测试见[阶段文档](performance/17-inplace-dax-seal/README.md)。

第 18 轮复用常驻的分块发布器，增加 ublk 与后台提前写出，并用版本化范围/位图缩小 memory 暂停协议。构建与配对测试见[测试方案](performance/18-checkpoint-pipeline/docs/TESTING.md)。

第 19 轮合并首次私有化、复用输入暂存、批量替换连续页映射，增加显式目标池及元数据准备，并共享后台写出执行者。准备后写入期 KVM 缺页为零；与 OverlayBD 的剩余差异见[瓶颈分析](performance/19-write-path/docs/details/BOTTLENECKS.md)。

第 20 轮提前取得待用页引用，直接激活文件登记，在原 DAX 索引位置转换来源，并按批次刷新 TLB。准备后首次写缩短 3.4%，准备、封存及资源增量见[测试结果](performance/20-write-transition/docs/RESULTS.md)。

## 代码

```text
src/                  Rust 存储核心、控制程序、OverlayBD 与 NBD/ublk 服务
linux/idax/           guest 分层设备、私有页、映射交接
linux/patches/        当前 Linux/ext4/DAX 和 QEMU 补丁
linux/qemu/           QEMU 设备、宿主绑定与 checkpoint 控制
linux/env/            内核、guest 根盘与运行环境
tests/               Rust、Python、真实 KVM 功能测试
benchmarks/           当前实现与 OverlayBD（AgentENV）的性能、内存对照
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
