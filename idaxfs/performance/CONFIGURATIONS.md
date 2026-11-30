# 实验设置与测量方法

## 1. 当前机器和软件

| 项目 | 2026-11-29 配置 |
| --- | --- |
| 物理宿主 | Intel Xeon Platinum 8562Y+，128 逻辑 CPU，约 503 GiB RAM，swap=0，Linux 6.19.9+ |
| 存储 | PERC H755 Front，实验记录 ROTA=0；项目与输入位于 LVM/ext4 |
| 隔离测量宿主 L1 | 24 vCPU、24 GiB；Linux 6.19.9-idax-native-host；只读文件 THP、KVM 来源支持、MEMCG、PSI |
| L1 CPU 绑定 | 物理 CPU 0,2,…,46 |
| 被测 VM L2 | 每台 4 vCPU、3 GiB；QEMU 8.2.2 加项目设备；Linux 6.19.9 加 IDAX/ext4 补丁 |
| 四实例结构 | 父 VM 加三个完整恢复的 child |
| L2 vCPU 分区 | L1 的 `[0,2,4,6]`、`[1,3,5,7]`、`[8,10,12,14]`、`[9,11,13,15]`；控制与后端使用 16–23 |
| 调频/内存去重 | 宿主 schedutil；KSM 关闭；QEMU mem-merge=off |
| 文件系统 | 相同 ext4 内容，4 KiB 块，noatime；应用任务盘 6 GiB |
| 块设备后端 | ublk、单队列、16×256 KiB=4 MiB 缓冲；两侧 data FD 为 O_DIRECT |
| 持久化 | ext4 freeze/写回、journal、durable FLUSH/FUA 与原生封层 |
| RAM 回收 | 两侧 free-page-reporting/hint，`page_reporting_order=9`，至少 2 MiB 的空闲块；观察等待 3 s |
| 来源策略 | 文件级聚集布局；训练范围预登记；adaptive；未训练文件门槛 512 KiB；大页提示阈值 64 KiB；策略缓存开启 |
| 回收时机 | 整段工具后的准备窗口回收来源缓存和临时控制器对象 |
| 检查内核 | KASAN/lockdep 独立运行；正常时延使用 basic |

内存优化的构建记录为 basic #216、KASAN #138、host #9；启动优化复用相同内核/QEMU/后端，14 个相关文件直接字节比较一致。逐批实际配置见[内存构建记录](data/20261129-memory-footprint/selected/artifacts.json)、[启动实现记录](data/20261129-startup-preparation/final/implementation.json)及[最新 lab.json](data/20261129-startup-preparation/final/app/lab.json)。

## 2. 对照含义

OverlayBD 使用普通 ext4 文件缓存，经 virtio-blk/ublk 访问原生后端。IDAX native 的私有写入沿用相同持久层，共享范围经来源设备直接访问宿主页。两侧使用相同镜像、CPU 分配、RAM、Direct I/O 和持久语义，IDAX 额外准备的清单、映射与回收成本计入对应阶段。

`s1` 表示包含预生成清单和二进制发布的当前实现；`s0` 为启动优化前冻结的内存优化版；内存实验中的 `native` 对应那一版的候选，`n0` 是更早的按需 fanout 版。脚本兼容历史入口，默认参数未全部切换到 S1，运行时按[复现命令](TESTING.md)显式选择。

当前报告比较存储/文件系统路径及测试控制流程。应用镜像和轨迹来自 Agent 任务，性能矩阵运行在项目 QEMU 测试环境中。

## 3. 负载和冷态

| 组 | 动作与初态 |
| --- | --- |
| app | Xarray #6992 镜像中冷导入、热导入、grep、两个 groupby pytest；完整进程计时 |
| app-branch | 相同前缀导入与修改后保存，恢复三个 child；四 VM 并发两次导入和 groupby |
| access | 256 MiB mmap 逐 4 KiB 页读一个字节；32 MiB read，以 1 MiB 请求读取；分别测冷、热与重建 guest 映射 |
| sparse | 256 MiB 文件中的 1024 个不重复 4 KiB 页，实际触及 4 MiB |
| branch | 父 VM 读 256 MiB、改 4 MiB，保存并恢复三个 child；重读共享范围及父 VM 未读的 32 MiB |
| startup-read | 三个独立 inode/物理范围分别测冷 mmap、冷 read、稀疏首访；另测热正文重建映射 |

每个应用样本开始前定向释放相应来源正文，mincore 核对驻留为 0。启动优化还逐次清除清单缓存。样本内保留自然访问形成的缓存。读机制实验在每个冷子例前核对正文与 guest 状态；`startup-read` 保存完整墙钟、驻留核对时间及扣除核对后的含 open 时间。

“重建 guest 映射”保留宿主正文和既有 EPT；“恢复新 VM”重新建立 EPT；“父 VM 未读”描述 guest 访问历史，宿主可能已经预读该来源。报告分别列出这三类初态。

文件布局依据独立冷导入训练记录生成。训练数据和验收动作分别保存；同批 IDAX/OverlayBD 使用同一布局。最近性能矩阵主要覆盖 Xarray，跨任务和未训练后缀在后续计划中补充。

## 4. 时间与统计

| 指标 | 边界 |
| --- | --- |
| 总启动 | 读取清单前开始，包含后端/VM 创建、清单核验、绑定、发布、登记、策略和临时对象释放，到 ready |
| 首工具完成 | 与启动相同起点，连续计时到冷导入完成 |
| 工具时间 | 命令启动到子进程退出，另报 CPU、缺页与 I/O |
| 普通 checkpoint | freeze 到 thaw；报告中的 `checkpoint_ms` 还包含随后来源退休 |
| 完整分支 ready | checkpoint 开始，到父 VM 和三个 child 全部恢复并 thaw |
| 并行后缀 | 四 VM 执行后缀到全部完成的墙钟；单动作取当轮最慢 VM |
| 微基准扫描 | probe 内部逐页访问；文件 open 和驻留核对单列 |

各方绝对值分别取中位数；比值先在同轮相除，再取中位数。因此表中比值可能不同于两个中位数直接相除。阶段中位数也不一定相加等于总时间中位数；闭合检查按单个样本进行。

内存优化主矩阵五组×三方×三轮=45 个样本，四实例应用追加三方各三轮，总共 54 个。四实例应用性能/内存使用六轮，连续完整 ready 只有追加三轮。

启动优化 17 个样本：app 三方各三轮；app-branch 两版 IDAX 各三轮；startup-read 两版各一轮。三方顺序轮换，两方交替。读筛查单轮只给出该次观测，尾延迟与分布需追加独立轮次。

## 5. 内存范围

PFN 并集覆盖 QEMU、backend、控制器/辅助进程、来源正文与索引、保留的 RAM/磁盘快照及相关 backing，包括映射外和打开后已删除的实验文件。相同物理页只计一次，分区合计必须闭合。

guest Cached、设备描述、PSS 属于分解项，与 PFN 总量分别展示。PFN 并集未覆盖的宿主内核分配由 cgroup kernel 和页表计数补充；内核 `memory.peak` 为峰值主指标，100 ms 趋势用于对齐时间。观察器位于被测 cgroup 外。

详细文件驻留、FIEMAP 和来源事件独立运行。共享检查按封存来源/代次/偏移比较 PFN，KSM 关闭；镜像内容和写隔离采用直接字节比较。离线准备的时间、产物大小和实际驻留另报。
