# 设计演进与保留结论

## 2026-11-13：OverlayBD native P3/P4

原 upper 原位封层并持久发布镜像配置，复用 native index 与 lower 引用；恢复处理封层尾部不完整、已封层未发布、已发布三个位置。驻留缓存交接按来源 inode 合并物理区间，批量绑定；保留固定普通页的写入权威性。只为实际来源范围登记设备页，来源和描述共用有序退休队列，引用退出后释放；native 文件打开线程池固定上限，双方 VM 接入空闲页报告。完整 VM 快照保存绑定身份与坐标，恢复前重建只读来源，设备加载时再次校验。

交付包括 E3 两代连续访问、E4 四 VM、E5 固定两个活跃版本的 16 代运行、E6 冻结 Prettier 命令，以及完整 VM 保存、双恢复和写隔离。配置、逐轮门槛及大写集交接瓶颈见[阶段报告第 14 节起](../improvement/20261112-overlaybd-native/RESULTS.md#14-p3p4-实现与实验配置)。

## 2026-11-13：OverlayBD native P2

普通 ext4 inode 的 `mapping->i_pages` 同时保存不可变来源条目和普通私有 folio。首次修改完成来源转换，后续访问、dirty/writeback 与回收复用 Linux page cache；来源通过 native index 和只读 FD 传递，设备描述随来源及 PTE/GUP 引用退出。连续覆盖采用 256 KiB 批量映射撤销，并在全部私有化后用 64 页 fault-around 恢复映射。

G2 在 `schedutil` 主配置下完成：E2 五组配对、G2 规定的 E1 私有热读/同步五组回归和 KASAN/lockdep 检查通过。完整 E1 扩展回归的 256 KiB 操作 P99 未达标；`performance` governor 敏感性测量也有未达标项，mapped-store 附加诊断保留首次转换差额。配置与分解见 [P1/P2 结果](../improvement/20261112-overlaybd-native/RESULTS.md)。这是 P2 交付时的状态；后续 P3/P4 记录见上节。

## 2026-11-13：OverlayBD native P1

增加 `idax-overlaybd native-*` 独立模式，使用普通 ext4/page cache 与原生 LogStructured data/index；FLUSH/FUA 共用跨队列同步屏障。增加 native 来源类型和索引查询，持有不可变来源引用并核对 active upper 优先级。本地构建关闭内容摘要和预合并索引摘要缓存。

E1 五组配对、双队列同步重开及 Rust/Python 回归通过。配置、逐轮数值与瓶颈分解见 [P1 结果](../improvement/20261112-overlaybd-native/RESULTS.md)。后续 P2–P4 变化见上节。

本页串联当前设计的来源。优化数据集中在 [历史结果](../improvement/history/RESULTS.md)和[性能结果](../performance/RESULTS.md)，当前机制见[架构](ARCHITECTURE.md)。

| 阶段 | 设计变化 | 实测或实现留下的结论 |
| --- | --- | --- |
| A11：混合访问 | 共享 DAX 页和私有 RAM folio 统一文件内容；维护 mmap 别名 | 私有页归 IDAX upper 管理，额外页状态和转换成本从此存在 |
| A14：原位封层 | 私有页写回 OverlayBD；原 upper 文件保留 inode/正文位置并封层 | 封层可以复用宿主正文，但 guest 私有页转共享仍需映射交接 |
| P12～P16：写回和发布 | 有界写回、稳定槽、共享租约、运行期 staging、批量共享 fault | P16 的 256 MiB 准备场景暂停加首遍访问为 157.26/21.38 ms，恢复后的重新映射成为主成本 |
| P17：同页封存 | RAM folio 改由 tmpfs 池提供，封层保留物理页身份 | 减少 checkpoint 后重新 fault，同时增加池与持久 upper 两套正文及生命周期 |
| P18～P20：内存 checkpoint | KVM 保留映射，memory ACK 后后台保存；预备页、原位索引转换和批量 TLB | 小写集暂停下降；前代持久化依赖、准备对象和来源登记继续存在 |
| 11 月 10 日：索引和 mmap | 批量树更新、范围锁和 mmap 输入处理 | 大块覆盖获益；首次共享转私有仍有 PTE、rmap 和 TLB 成本 |
| 11 月 10 日：普通写和池地址 | 无 VMA 写跳过映射登记；稀疏页描述；绑定回收 | 无映射写减轻维护；可写池登记和来源设备描述仍随地址生命周期保留 |
| 11 月 11 日：内存占用 | ublk 128→4 MiB、紧凑 manifest、receipt 身份共享、封存后释放持久副本缓存 | Prettier 四 VM 总量下降约 54%，仍比 OverlayBD 高 134 MiB |

## 原生路线改造前的结构性成本

取消池会恢复早期 guest 私有 RAM 页与 upper 文件缓存两份正文。早期自有私有页、写回序号、恢复记录和 mmap 登记也会继续存在。下一版通过合并职责改变这些成本：普通 page cache 持有私有页，ext4 原生路径写回，OverlayBD 原生索引负责恢复和封层，封存文件成为共享来源。

当前后端和控制器在小源码负载中的驻留已接近 OverlayBD；保留 4 MiB 缓冲、紧凑来源、批量映射与 inode 复用。主要改造对象是重复私有状态、重复持久提交、checkpoint 索引构造和固定设备描述。

## 文档与实验归属

| 目录 | 维护内容 |
| --- | --- |
| [docs](README.md) | 当前实现、构建、语义和瓶颈 |
| [performance](../performance/README.md) | 关键实验入口、配置及结果 |
| [improvement/history](../improvement/history/README.md) | 三轮优化的合并设计和历史数据 |
| [improvement/20261112-overlaybd-native](../improvement/20261112-overlaybd-native/README.md) | 原生路线设计、分阶段实现与验收 |

已实现机制见 [ARCHITECTURE.md](ARCHITECTURE.md) 与 [NATIVE-CHECKPOINT.md](NATIVE-CHECKPOINT.md)，实测结论见 [performance/RESULTS.md](../performance/RESULTS.md)。
