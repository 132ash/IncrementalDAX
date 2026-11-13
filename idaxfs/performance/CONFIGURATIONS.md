# 配置与测量口径

## 对照配置

两个系统使用同一 ext4 镜像、guest 内核、QEMU、CPU 亲和性与普通 RAM。基础层文件在各组启动前定向驱逐，之后保留自然访问形成的缓存。每组新建 upper 和 VM，交替两个系统的执行顺序。

| 项目 | 2026-11-10 历史配置 | 后续关键实验配置 |
| --- | --- | --- |
| 宿主 | 双路 Xeon Platinum 8562Y+，128 逻辑 CPU，约 503 GiB RAM | 同一宿主独占实验窗口 |
| VM | 4 vCPU、3 GiB RAM、1 GiB 数据盘 | 保持一致 |
| ext4 | 4 KiB 块、65,536 inode、32 MiB journal、noatime | 保持一致 |
| 数据通路 | ublk，virtio-blk cache=none | 保持一致 |
| ublk 缓冲 | IDAX 128×1 MiB；OverlayBD 16×256 KiB | 两边16×256 KiB，共4 MiB |
| CPU | 第 i 台 VM：2+8i、4+8i、6+8i、8+8i；控制与后端：34、36、38、40、42 | 保持一致 |
| 调频与去重 | performance；KSM 关闭；QEMU mem-merge=off | 保持一致 |
| 采样 | 主批次5轮计时、3轮内存；补测3轮 | 关键性能实验3轮，功能转换场景1轮 |
| checkpoint | IDAX 内存发布后持久化；OverlayBD freeze、restack、同步命名快照、thaw | 按新路线统一为原生持久封层和共享交接 |

历史 ublk 预算差为124 MiB/实例。2026-11-11 已将 IDAX 默认预算收敛到4 MiB；最新优化结果见[历史优化汇总](../improvement/history/RESULTS.md)。每批 `plan.json` 保存实际负载和调度，`summary.json` 保存逐轮测量。构建检查使用源码和产物修改时间；保留版本、路径与运行配置。

2026-11-10 的主批次使用自然基础层缓存；`base-cache-evicted-20261110` 使用定向驱逐后的基础层，`capacity-256m-20261110` 将盘容量改为256 MiB，`guest-peak-1g-20261110` 记录1 GiB初始化峰值。批次分别统计。2026-11-09微基准使用P20池实现，256 MiB IO工作集；细粒度参数随每条样本保存。

## 计时与统计

| 指标 | 起止 |
| --- | --- |
| 文件命令 | guest启动命令到子进程退出，另列CPU时间 |
| IO | C probe 内部读写循环，另列fsync次数与累计耗时 |
| checkpoint暂停 | guest开始冻结/准备到安装新视图并恢复 |
| 请求至持久确认 | host发出请求到数据和命名快照持久化完成 |
| 恢复首遍读取 | 恢复后立即读取指定文件或整个工作集 |
| 活动周期 | 浏览、修改、checkpoint和恢复的组墙钟 |
| 启动加活动 | 初始化加活动周期 |

暂停、durable和首遍读取分别报告。后台持久化与恢复可能重叠，按照原始时间戳计算组合区间。微基准报告循环内耗时；Agent命令包含进程启动和输出捕获。

同一轮的多个VM合为一个样本，再计算独立轮次的中位数、最小值、最大值与配对比。内容校验在正式计时后执行。内存观测放在独立轮次；正式耗时只使用计时轮。

## 内存口径

工作区实验在启动、共同读取、第1轮修改/持久化、第2轮修改/持久化六处观察。只在这些边界运行采集工具。

- QEMU和后端PSS用于分解组件成本；控制器PSS单列。
- 实验基础层、upper、索引与描述文件按device/inode去重，统计实际驻留页。
- QEMU、后端和实验backing的物理页按PFN取并集，得到物理总量；进程与文件缓存的重叠只计一次。
- 共享正文分别列出跨VM共用的物理字节，以及相比每VM各持一份减少的重复字节。
- guest的meminfo、进程堆和文件缓存用于解释QEMU内部构成，与宿主物理总量分别列示。

历史物理页并集覆盖QEMU、后端和实验backing；控制器PSS及宿主内核分配另列。后续阶段验收按新计划补齐控制器私有部分和新增设备描述成本。比较绝对总量，同时比较1→4 VM的增量。

## 固定工作区输入

| 任务 | 文件数 | 源码字节 | 主要修改文件 |
| --- | ---: | ---: | --- |
| Prettier #6604 | 5,840 | 11,068,765 | src/language-js/needs-parens.js |
| Sphinx #7590 | 1,415 | 16,049,654 | sphinx/domains/cpp.py |
| Xarray #6992 | 320 | 7,473,837 | xarray/core/dataset.py |

固定任务版本与编辑保存在 `fixtures/<任务>/workload.json`、`edit.py`、`original-source`。默认使用Prettier验证小文件、搜索和共享；另两个任务保留历史复现输入。

## Native P3/P4 配置

原生阶段采用 4 vCPU、3072 MiB RAM、1 GiB ext4、`noatime`，单 ublk 队列和 4 MiB 缓冲。vCPU 固定宿主 2/4/6/8，后端 10/12，模拟线程 14/16；`schedutil`、KSM 关闭。双方启用同样的 free-page reporting/hint；报告最小 order 和 3 秒内存稳定窗口写入每次 config。来源按 128 KiB 最小文件策略选择，25,804 B 源码保留普通缓存。冷/热 base 的条件分别记录，计时内不驱逐缓存。

E3/E6 以完整连续流程与分段耗时配对，E4/E5 以扩大 PFN 并集计内存。完整 VM 保存/恢复独立记录，含外部来源绑定和恢复后实际读写。负载、字节量、耐久完成边界和正式配置见 [阶段报告](../improvement/20261112-overlaybd-native/RESULTS.md#14-p3p4-实现与实验配置)。
