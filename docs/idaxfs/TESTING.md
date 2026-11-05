# 测试方案与复现

当前 checkpoint 专项位于 [performance/16-checkpoint-handoff](../performance/16-checkpoint-handoff/README.md)，覆盖运行期增量登记和共享页批量缺页处理。完整读写与多 VM 内存对照保留在[第 15 轮](../performance/15-full-evaluation/README.md)。对照为 OverlayBD 的 AgentENV ublk 服务，已应用 [FLUSH 修复](details/agentenv.md)。

## 当前专项

| 类别 | 本轮执行 |
| --- | --- |
| Checkpoint 配对 | IDAX / OverlayBD：64 页准备完成、65,536 页准备完成、65,536 页立即切分、持续写入、突发写入；每项三轮，主对照选取六次 VM 运行、30 个快照 |
| 读写回归 | IDAX 共享/私有读和五类写，1/16 线程，每项一秒；两台 VM、两个快照，与第 15 轮对应数据比较 |
| 内存回归 | 一台 IDAX VM：共享读取 64 MiB，再修改 4 MiB；采集实际 PFN 并集与 PSS |
| 正确性 | Rust/Python、basic/KASAN 文件系统与跨代映射、匿名 COW、权限和 EOF 边界、旧页引用回收 |

主表每项采用最终实现的三轮数据。目录维护与显式准备边界修正后，仅补测 IDAX 的三个 checkpoint 场景组；OverlayBD、读写和内存回归保留首轮数据。各阶段独立保存源码和二进制指纹，中间诊断样本一并归档，来源见[专项记录](../performance/16-checkpoint-handoff/README.md)。

持续和突发负载在应用运行时每秒准备一次范围。主表的暂停加入停写后等待准备线程退出的时间，后台登记的耗时、CPU 与页数单列。每轮同时保留冻结到解冻的原计时，供历史比较。准备完成场景继续报告写入结束至持久化确认，包含 fsync 和准备等待。

首次遍历对每个 4 KiB 页读取一个字节，共遍历 256 MiB；同时记录 minor fault（无需磁盘读入的缺页）和 major fault（需要磁盘读入的缺页），以及切分前后页表中仍有效的映射数量。批量缺页处理复用一次文件范围查询，最多安装 64 页的只读共享映射；`dax.idax_fault_around_pages=1` 可选择原单页路径。

## 第 15 轮完整测试矩阵

| 类别 | 场景 | 样本安排 |
| --- | --- | --- |
| 热读 | 共享层、私有页；4 KiB 固定置换、64 KiB 顺序；1/4/16 线程 | 每系统一台 VM，12 项各 3 秒 |
| 写与混合读写 | 同文件/多文件 4 KiB 随机写、64 KiB 顺序写、4 KiB 混合读写、写入＋fsync；1/4/16 线程 | 每系统一台 VM，15 项各 3 秒 |
| 首次访问 | 64 MiB 文件第一遍与第二遍顺序读 | 随读测试执行 |
| checkpoint | 64 页准备完成、65,536 页准备完成、65,536 页立即切分 | 每系统一台 VM，每场景连续三轮 |
| 运行中 checkpoint | 持续写入、突发写入 | 每系统每场景一台 VM，各三轮 |
| 实际内存 | 1/4 台 VM 共享同一 64 MiB 文件；四台各修改相同的 4 MiB 范围 | 每系统一组，三个阶段各采集一次 |

性能 VM 顺序在场景之间交替。每项预热 0.25 秒后计时，关闭热路径剖析和宿主嵌套调用跟踪。固定置换表示按可复现的打乱顺序遍历同一组页。普通写在末尾 fsync 之前结束计时；同步负载每线程每写 1,024 页执行一次 fsync，吞吐包含同步等待。混合负载单线程交替读写，多线程由成对读写者访问同一区间，分别记录读、写完成率。

读测试的私有页由全量覆盖并同步得到。首次访问指新挂载后的第一遍读取，记录其宿主缓存准备方式；内存测试在启动前逐文件执行 `fadvise(DONTNEED)`，移除镜像制作带来的宿主缓存驻留。

## 资源与指标

性能 guest 使用 16 vCPU、4 GiB RAM、1 GiB 设备，读写和持续轨迹工作集为 256 MiB、4 个文件。IDAX 私有页预算为 1 GiB。vCPU 固定到宿主 CPU 2、4、…、32，后端与控制器固定到 34、36、…、42。内存实验每 VM 为 4 vCPU / 1 GiB RAM，关闭 QEMU 的相同页合并。

| 指标 | 含义 |
| --- | --- |
| MiB/s、Mops/s | 每秒完成的 MiB 数据量、百万次操作数 |
| CPU ns/op | guest 探针的用户态与内核态 CPU 时间之和除以操作数，包含数据填充和校验 |
| p50、p99 | 单次操作延迟的第 50、99 百分位；fsync 延迟单列 |
| checkpoint 暂停 | guest 开始切分至完成解冻的墙钟时间；当前持续/突发主表另加准备线程退出等待 |
| 持久化确认 | guest 收到 durable ack 的时刻；另列从写入结束开始计算的总等待 |
| 准备等待、首次访问 | 切分前的 fsync/范围准备，以及解冻后的第一遍和第二遍访问 |
| 唯一缓存占用 | 文件映射与宿主层文件缓存的实际 PFN 并集，每个物理页只计一次 |
| PSS | 共享页按映射者分摊后的 QEMU 与后端进程内存 |

PFN 是宿主物理页编号，采集路径见[内存计量](details/memory.md)。checkpoint 三轮全部纳入中位数与最小～最大值，完整表格保留逐轮暂停。持续/突发使用相同的应用活跃时间轨迹，先预运行 20 秒，再按轮次切分；暂停期间停止注入，记录暂停和恢复访问的成本。

## 正确性

| 层级 | 覆盖 |
| --- | --- |
| Rust / Python | 分层索引、持久化、分支、回收、NBD、二进制协议、绑定、预准备、事务重放 |
| basic / KASAN guest | read/write/mmap、短复制、别名、fork、truncate、打洞、权限、时间戳；原 fd/VMA 跨两代 checkpoint |
| 文件系统压力 | 每个 profile 执行五个 fsx 种子各 20,000 次操作，fsstress 八个 worker 各 4,000 次 |
| 共享与恢复 | 四 VM 共享和独立 COW；同步后终止 VM/服务，再重开与独立读回 |
| 故障与回收 | BIO 错误、分配失败重试、映射登记失败、被引用的旧页、缓存压力和退休任务等待 |
| 异步索引 | 固定 1 MiB 重复覆盖 1/100 遍；零写、TRIM、服务重启与 epoch 切换 |
| OverlayBD 同步 | 真实 ublk 上的 fsync、fdatasync、O_DSYNC，检查数据/索引同步和重开读回 |
| 性能快照 | 每个封层由独立 OverlayBD reader 展开，检查内容和 e2fsck；读写工作集另做全量 SHA-256 校验 |

KASAN 检查内存越界和释放后访问，lockdep 检查锁依赖。fsx 随机组合文件操作并校验内容，fsstress 并发执行文件系统操作。KCSAN 是采样式并发竞争检查，作为单独的扩展检查执行并与同内核原生 ext4 对照。

## 执行

从仓库根目录开始；构建依赖及基础根盘见[构建环境](details/build.md)。

```bash
source incremental-dax/env.sh
python3 performance/15-full-evaluation/validate.py --output results/full-local
python3 performance/15-full-evaluation/measure.py \
  --output results/full-local --seconds 3
```

当前专项在构建与正确性验证后执行：

```bash
python3 performance/16-checkpoint-handoff/measure.py --output results/checkpoint-local
python3 performance/16-checkpoint-handoff/summarize.py --input results/checkpoint-local
```

审计和性能顺序执行。验证入口可加 `--build` 安装当前源码并构建内核/QEMU。性能入口保存源码与二进制 SHA-256；同目录重跑时核对指纹并复用已完成场景，失败尝试保存在 `attempts/`。通过独立快照校验后，保留控制记录并清理该场景运行盘。

当前验证、证据归档和表格生成命令见[专项入口](../performance/16-checkpoint-handoff/README.md)；完整范围与同步验证见[第 15 轮入口](../performance/15-full-evaluation/README.md)。`results/`、`build/`、`runtime/` 为本地产物，提交的测量证据位于实验目录 `evidence/`。
