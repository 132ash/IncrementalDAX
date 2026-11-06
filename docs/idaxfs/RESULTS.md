# 当前实现的关键结果

第 17 轮新增可选的 durable 同页封存路径：写入使用共享设备页，checkpoint 保留已存在的应用页表和物理页，下一次覆盖写入新一代 Q。数据、索引和发布记录持久化后恢复应用。

实现保留第 12–16 轮的批量读写、写回、范围 fsync 和运行期增量登记。池路径取消持久文件正文预热，在持久发布后释放写回文件缓存。默认 RAM upper 路径继续保留。

[本轮结果](../performance/17-inplace-dax-seal/docs/RESULTS.md) · [全部测量表](../performance/17-inplace-dax-seal/docs/TABLES.md) · [实现细节](../performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md) · [证据](../performance/17-inplace-dax-seal/evidence/README.md)

## 同页与版本验证

basic、KASAN、KCSAN 均通过两代切分：原 mmap、共享别名和 fork 保留 guest PFN；封存后新 mmap、pread 和原映射内容一致。原生触达探针的 minor/major fault 均为零。生产 VM 和存储服务退出后，四台消费者读取同一宿主 PFN；下一代写 Q 后，快照仍读取 P。

PTE 是应用页表项，PFN 是物理页编号。guest PTE 连接应用地址和虚拟机物理页；KVM 的二级映射连接虚拟机地址和宿主页。二级映射的权限更新和恢复访问均计入本轮时间。

## Checkpoint

每项三轮，以下为“暂停＋首次读取”的中位数，单位毫秒。`prepared` 在计时前完成 fsync 和范围登记，`immediate` 写完即切分。

| 场景 | 池路径 | 原 RAM 路径 | OverlayBD |
| --- | ---: | ---: | ---: |
| 256 MiB mmap，prepared | 154.46 | 181.92 | 21.34 |
| 256 MiB mmap，immediate | 948.01 | 973.53 | 790.40 |
| 256 MiB pwrite，prepared | 168.01 | 156.57 | 22.00 |
| 持续写入 | 59.78 | 63.29 | 121.66 |
| 突发写入 | 49.40 | — | 150.83 |

mmap prepared 的总时间比原 RAM 路径减少 15.1%；其中暂停由 44.80 ms 增至 47.46 ms。pwrite 的映射在切分前已失效，该场景总时间增加 7.3%。完整阶段时间、普通读写、延迟和 CPU 见[测量表](../performance/17-inplace-dax-seal/docs/TABLES.md)。66 个性能快照与四个内存实验快照均完成独立读回、内容校验和 e2fsck。

## 实际缓存占用

64 MiB 文件，四台 VM 各覆写 4 MiB；按应用映射、池驻留和宿主文件缓存的 PFN 并集计量。共享页只计一次，KSM 相同页合并关闭。单位 MiB：

| 阶段 | 池路径 | OverlayBD |
| --- | ---: | ---: |
| 单 VM 共享读 | 74.05 | 128.56 |
| 四 VM 共享读 | 74.39 | 320.92 |
| 四 VM 各写 4 MiB | 107.56 | 336.96 |
| 四 VM 封存 P | 144.38 | — |
| 四 VM 再写 Q | 177.58 | — |

池路径封存后的 144.38 MiB 包含 63.82 MiB 持久索引与元数据缓存。四 VM 的 QEMU、后端和控制器 PSS 分别为 1,779.45、739.75、271.16 MiB；进程内存成本见[详细结果](../performance/17-inplace-dax-seal/docs/RESULTS.md)。

## 交付范围与历史结果

本次完成共享设备页、durable 同页交接、引用生命周期及相关回归。memory 提前恢复需要独立的文件系统内存切分屏障和后台持久化；跨代回收需要持久来源回退与统一驻留预算。这两部分继续按[完整计划](../performance/17-inplace-dax-seal/docs/PLAN.md)推进。

[第 16 轮交接优化结果](RESULTS-p16.md) · [第 15 轮完整对照](../performance/15-full-evaluation/TABLES.md) · [早期基线](RESULTS-baseline.md)
