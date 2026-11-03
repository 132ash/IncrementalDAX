# 测试方案与复现

测试由存储核心回归、真实 KVM 文件系统验证和少量配对性能实验组成。当前报告与历史基线统一位于 [优化目录](../performance/12-checkpoint-fsync/RESULTS.md)，原始证据归档见 [evidence](../performance/12-checkpoint-fsync/evidence/README.md)。每次新实验使用独立临时输出目录，归档核验后清理；`results/` 已忽略提交。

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

工作集为 256 MiB 非零数据、4 个文件，设备 1 GiB；guest 16 vCPU / 4 GiB RAM，IDAX 私有页预算 1 GiB。vCPU 绑定宿主 CPU 2、4、…、32，后端绑定 34、36、…、42。线程绑定 guest CPU，探针主线程自由调度。每项预热 0.25 秒后计时，关闭热路径剖析，保留批次边界写回计数。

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

## 第 12 轮 checkpoint/fsync 优化

```bash
# 所有命令在 incremental-dax/，先 source env.sh 并构建当前源码。
python3 benchmarks/compare.py --suite sustained --output results/p12-sustained
python3 benchmarks/compare.py --suite burst --output results/p12-burst
python3 benchmarks/compare.py --suite sustained --background off --repeats 1 --output results/p12-background-off
python3 benchmarks/compare.py --suite checkpoint --warm-pages 64 --repeats 1 --output results/p12-warm
# 已有本地固定 Docker 镜像时提取应用，不在计时中下载或安装依赖。
python3 benchmarks/prepare_prettier.py
python3 benchmarks/run.py --application-root build/prettier-6604 --rounds 4 --output results/p12-prettier
# 串行运行完整性能矩阵，完成项可重用，失败尝试另存。
python3 performance/12-checkpoint-fsync/measure.py --prune-runtime --output results/p12-all
```

持续轨迹默认预运行 20 秒，观测 120 秒（12 次交接）。突发轨迹每 10 秒前 2 秒 mmap 写，第一次交接在预运行后的第 8 秒；最后一轮交接后补齐 2 秒。使用固定应用活跃时间序列，也记录实际执行时间以识别跟不上注入速率的情况。首次/第二次完整映射遍历覆盖 65,536 页，热区遍历覆盖 8,192 页。同步内容校验和每个快照的独立热区 SHA-256 检查不计入暂停或访问时间。

默认启用常驻 worker、8 MiB staging 和事件控制；`--no-preload`、`--no-stage` 可作消融。`--discard-verified-images` 只删除本次生成且完成独立校验的 raw 快照，保留结果和运行记录；配对入口默认使用它控制磁盘占用。后台写回故障注入单独关闭后台任务，以确保指定 fsync 消耗注入错误，持续轨迹另验证异步效果。

Prettier 使用原来的 32 个 action 和 Node 16.20.2，将 `/tmp` 输入放入被测挂载的 `app-tmp`，保留自然缓存及跨轮改码。每轮报告完整命令耗时和后台完成量，封层后独立核对 printer 文件；第四轮检查原 oracle。该复核使用文件系统 checkpoint，不保存进程内存映像。

`performance/12-checkpoint-fsync/retain.py` 保留压缩原始记录及源文件哈希，`summarize.py` 从这些记录重新计算统计。checkpoint p95 使用最近秩分位数：报告同时保存逐次运行 p95，主表 p95 汇总所有纳入轮次。三轮小变化实验只取后两轮（单次 p95 等于这两轮最大值）；持续轨迹使用全部 12 轮。如此小的样本不能解释为大量请求的稳定尾延迟。fsync 另保留每次运行内调用样本的 p95。

完整矩阵可加 `--prune-runtime`：在一个套件全部通过后，保留控制通道和 delta 记录，再删除该套件生成的临时运行磁盘。该选项不删除结果目录或失败运行；AgentENV 的 root 所有缓存需要已有的 `sudo -n` 权限。独立使用 `prune.py --results <本轮输出目录>` 具有相同行为。

`compare.py --background-mib-per-sec 64` 显式记录普通后台速率，达到脏页高水位时允许超过该值。初始不限速实现曾使热写性能回退，最终测量必须使用第 3 版方法和有水位的限速策略，不能混合早期试验的数据。
