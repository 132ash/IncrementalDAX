# 测试方案与复现

测试由存储核心回归、真实 KVM 文件系统验证和少量配对性能实验组成。原始记录统一位于 [results/current](../results/current/)，每次新实验使用独立输出目录。

## 正确性

| 测试 | 覆盖 |
| --- | --- |
| Rust | 层目录、索引持久化、视图、分支、checkpoint、引用回收、OverlayBD 和 NBD |
| Python | 运行时映射、绑定范围、持久化顺序、回执轮询、预热预算 |
| guest 功能 | read/write/mmap、非对齐和短复制、文件别名、fork、truncate、打洞、权限和时间戳 |
| 生命周期 | 原 fd/VMA 跨两轮 checkpoint、控制器重启、四 VM 共享及独立 COW |
| 持久化 | fsync 后终止 VM/服务，重开 upper、独立读取和 e2fsck |
| 故障 | 分配失败后的重试、BIO 错误记录、映射登记失败、旧页引用与回收 |
| 负载 | 五个 fsx 种子各 20,000 次操作；fsstress 8 个 worker 各 4,000 次 |

KASAN 检查越界和释放后使用，lockdep 检查锁依赖，KCSAN 采样检测并发数据竞争。KCSAN 记录保留访问类型、宽度和调用位置，并与同内核原生 ext4 对照。

```bash
source env.sh
bash tests/audit.sh --profiles basic kasan --output results/validation-local
# 添加竞争检查及原生 ext4 对照
bash tests/audit.sh --profiles kcsan --output results/validation-kcsan
```

`--build` 会先安装当前源码并构建内核和 QEMU。单项回归可运行 `cargo test --features overlaybd`、`python3 -m unittest discover -s tests/unit -v`，或 `tests/guest/` 下按功能命名的 runner。

保持构建产物和参数相同时，`--resume` 接续原输出目录，复用已通过的命令；失败尝试保存在 `attempts/`。

## 读写性能

工作集为 256 MiB 非零数据、4 个文件，设备 1 GiB；guest 16 vCPU / 4 GiB RAM，IDAX 私有页预算 1 GiB。vCPU 绑定宿主 CPU 2、4、…、32，后端绑定 34、36、…、42。线程绑定 guest CPU，探针主线程自由调度。每项预热 0.25 秒后计时，关闭剖析与诊断计数。

| 负载 | 代表配置 |
| --- | --- |
| 共享/私有热读 | 4 KiB 固定置换访问、64 KiB 顺序访问；1/16 线程 |
| 普通写 | 同文件/多文件 4 KiB 随机写、多文件 64 KiB 顺序写；1/16 线程 |
| 混合读写 | 4 KiB；单线程交替读写，多线程读写者成对访问；分别记录读、写完成率 |
| fsync | 每线程每写 1,024 个 4 KiB 页执行一次 fsync；1/16 线程 |
| checkpoint | 每次修改 64 页，三轮交接，取后两轮稳态结果 |

共享读访问不可变来源；私有读在全量覆写、同步后测量。读写前后进行内容校验，每个封层由独立 OverlayBD reader 读取，检查 SHA-256 和 e2fsck。普通写耗时在每项末尾 fsync 之前结束，fsync 负载包含同步等待。

吞吐以 Mops/s（每秒百万次操作）或 MiB/s 计量。CPU 成本为 guest 探针的 user + system 时间除以操作数，包含数据填充和校验。p50/p99 表示调用延迟的第 50/99 百分位。报告三次 VM 运行的中位数，波动较大的同步指标同时列范围。

```bash
python3 benchmarks/compare.py --suite read --seconds 10 --output results/read-local
python3 benchmarks/compare.py --suite write --seconds 5 --output results/write-local
python3 benchmarks/compare.py --suite checkpoint --output results/checkpoint-local
python3 benchmarks/memory.py --output results/memory-local
```

各性能命令依次执行，以保持相同机器资源条件。只比较 1/16 线程和上述代表负载。基线为[AgentENV（FLUSH 修复）](details/agentenv.md)；内存以[实际 PFN 和驻留页](details/memory.md)计量。
