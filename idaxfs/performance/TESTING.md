# IDAX / OverlayBD 实验指南

三个任务的修复内容、各条轨迹的区别和策略执行过程见 [任务与策略](WORKLOADS.md)。

## 输入与配置

三个任务 × 三种策略 × 4 / 7 条 rollout，共 18 个场景。每个场景执行 **OverlayBD→IDAX、IDAX→OverlayBD** 两对正常测量；另做一对详细 I/O 回放。每次执行一个场景，场景内部按策略并发。

| 项目 | 配置 |
| --- | --- |
| IDAX | 共享块索引与紧凑窗口实现，`min_native_bytes=0`；测量副本 `build/agent-performance/idax` |
| IDAX 生产实现来源 | `build/agent-performance/reference`；内核、QEMU、后端与来源逐字节一致 |
| OverlayBD | `build/agentenv-durable-target/release/uvm-ublk-daemon` |
| 任务 | `prettier-6604`、`sphinx-7590`、`xarray-6992` |
| 策略 | `grpo`、`bpo`、`tvcache-parallel` |
| 四条路径 | `backbone`、`early_1`、`early_2`、`late_1` |
| 七条路径 | `backbone`、`early_1–3`、`late_1–3` |
| L1 | 24 vCPU / 24576 MiB；当前 IDAX host 内核 |
| 每个沙箱 | 2 vCPU / 3072 MiB；KSM 关闭 |
| CPU | Xeon 8562Y+；24 个物理核固定 2.8 GHz；运行结束恢复原设置 |
| L1 CPU 分配 | 四条用 0–7，七条用 0–13；控制器和后端用 16–23 |
| 持久化 | durable FLUSH/FUA、文件和目录同步、完整 RAM/device 保存 |
| 留存范围 | 所有终态沙箱和真实分叉点快照保留至观察完成 |

每条 rollout 是一条完整终态轨迹，包含选中的 backbone。GRPO 独立执行每条路径；BPO 复用两个实际分叉点；并发 TVCache 从所选路径构造公共前缀树。四条路径重新执行完整调度。共享前缀执行一次，耗时和 CPU 也累计一次。

原始命令来自 `../motivation/experiments/exp3-RL-fork/workloads/`，回放清单位于 `performance/fixtures/rl-rollout/`。验证逐条比较原命令及终态文件字节，同时核对输入元数据。全部检查使用元数据和直接字节比较。

## 指标口径

| 指标 | 定义 |
| --- | --- |
| 工具累计时间 | 实际执行的全部工具命令 host 墙钟之和；并发命令分别累计 |
| 工具区间并集 | 对工具执行时间区间去重，反映至少一个工具在运行的时间 |
| 任务墙钟 | 从创建首个沙箱前到全部工具完成，包含启动、checkpoint、restore 和调度 |
| 工具 CPU | guest 命令进程树的 user + system；正常样本采集 |
| 沙箱总 CPU | VM、后端和控制器所属 host cgroup 的累计 core·s |
| 保存前处理（checkpoint） | 真实分叉点的冻结/写回、后端持久封层；IDAX 还包含来源目录更新、驻留文件页共享交接与映射准备 |
| 完整快照保存 | 从卸载 host 导出开始，到 RAM/device、根盘和元数据持久保存完成；包含保存前处理，结束点在父沙箱恢复执行之前 |
| restore ready | 从开始创建子沙箱后端到 RAM/device 恢复、来源关联及 thaw 完成 |
| restore 区间并集 | 所有恢复组的起止区间取并集，并发重叠只计一次 |
| restore 整组墙钟 | 从发起一次分支恢复到该组全部子沙箱 ready，包含共享准备 |
| 总内存 PFN 并集 | 全部 VM、后端、控制器、来源 backing 和保留快照的驻留物理页，同一页计一次 |
| 执行峰值 / 内存积分 | 从任务开始到工具完成的 cgroup memory.peak / memory.current 时间积分 |
| guest 文件缓存 | 各 VM 的 `Cached−Shmem`，保留分 VM 数值 |
| 文件数据缓存物理并集 | guest 普通文件缓存页映射到 host PFN，与 host 来源正文缓存去重；目录页、块设备缓冲页和 RAM snapshot 分开统计 |
| 文件逻辑 I/O | 普通文件 read/pread/readv、write/pwrite/writev 的成功返回字节、调用次数和 syscall 时长 |
| 同步 | 普通文件 fsync/fdatasync 的调用数和 syscall 时长；未调用记为“不适用” |
| 后端 I/O | 每个沙箱后端进程的 read_bytes/write_bytes、逻辑 rchar/wchar 和 syscall 次数；guest 块设备 I/O 单列 |

GRPO 没有分叉 checkpoint 和 restore，这两项记为“不适用”。restore 累计值是所有子沙箱耗时之和；单组等待看整组墙钟，整场恢复活动时间看区间并集。结果同时保留逐子沙箱分项。

总内存已经包含 guest RAM、来源和快照缓存，缓存分项用于解释占用。正常样本的 page cache 在全部工具完成、清理前观察；详细回放另记录每个根沙箱首次工具前和真实 checkpoint 后的 guest 页分类，切点记录标注对应父沙箱。guest 先读取页标志和 inode 类型，随后通过 QEMU 的 GPA→HVA 翻译和 host pagemap 获取 PFN。kernel 结构偏移由同一 guest 配置编译验证，记录在 `build/agent-performance/cache-layout/`。

详细 I/O 回放使用 strace 跟踪原命令进程树，排除管道、socket、设备和 proc/sys 文件。临时文件（包括已删除但仍打开的文件）的成功字节 I/O 纳入统计。汇总时重新扫描全部原始 trace，核对每次调用都归入文件 I/O、排除项或失败项；`recovered_deleted_calls` 记录从 `(deleted)` 注记补入的调用。mmap 的缺页计数和块设备读写另列。每个后端只归属自己的沙箱；共享 L1 设备 I/O 以整场 cgroup 计数保存，不重复分摊给并行工具。

正常耗时、CPU 和内存来自未跟踪样本。详细回放的原始 trace 压缩保存，工具耗时与正常回放的比值用于呈现采集开销。

## 运行与复算

输入磁盘为 `build/sparse-agent-lab-fixtures.ext4`，其 packed 正文保存在磁盘内；`build/sparse-agent-fixtures/*/base.ext4` 由只读导出提供。离线输入位于 `build/agent-performance/offline/`。构建与首次准备见[构建指南](../docs/BUILD.md)。

在 `incremental-dax/` 下执行：

```bash
/usr/bin/python3 performance/scripts/core_agent_prepare.py

/usr/bin/python3 performance/scripts/core_agent_suite.py \
  --output results/performance/20261202-agent-comparison/normal \
  --implementation build/agent-performance/idax --counts 4 7 --pairs 2

/usr/bin/python3 performance/scripts/core_agent_suite.py \
  --output results/performance/20261202-agent-comparison/io \
  --implementation build/agent-performance/idax --counts 4 7 --pairs 1 --io-trace

/usr/bin/python3 performance/scripts/core_agent_report.py
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

`--tasks`、`--strategies` 可选择场景，`--resume` 跳过成功记录。失败记录保留，重跑使用新目录。完整参数、顺序、CPU 设置、开始结束时间和退出码保存在 suite 与 CPU JSON 中。

原 OverlayBD 七条基线保留 9 个场景，原 IDAX 保留 3 个场景各两次。新旧绝对值分别保留；正式比值使用当前相同环境的配对样本。新 OverlayBD 测量同时用于校准旧基线的频率和 L1 内核差异。

## 验收

每个样本核对路径、动作、叶子、创建 VM、checkpoint 和 restore 数量；检查冷来源、O_DIRECT、资源配额、清理和无 OOM。每对样本逐条比较命令和终态文件字节。管道退出码差异保留在 audit 中，结合实际输出与终态产物判断。

数据以 sample_id 关联；样本表保存 raw_path。`coverage.csv` 列出 18 个场景的双方正常次数、详细 I/O 次数和各项状态。
