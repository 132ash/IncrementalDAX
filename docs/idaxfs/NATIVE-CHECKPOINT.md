# Native checkpoint 与 VM 恢复

## 数据路径

native 模式使用普通 ext4、Linux page cache 与 OverlayBD LogStructured upper。文件写回、journal、FLUSH/FUA 共用 native data/index 持久化路径。checkpoint 在冻结文件系统后封存 upper，使驻留文件页能够引用同一 sealed inode 的正文。

```text
应用停止写入 → ext4 freeze/写回 → native checkpoint
→ 原位 seal + data/index sync → 创建独立名称的新 upper
→ 持久发布快照配置与当前 image.json
→ 驻留范围解析/批量绑定 → 并行 EPT 预建与文件 PTE/缓存交接 → 汇合完成 → thaw
```

接口和计量入口：

| 层 | 入口 | 职责 |
| --- | --- | --- |
| OverlayBD | `ImageFile::native_snapshot` | 原位封层、复用 live native index、发布持久配置 |
| ublk 服务 | `native-serve` 的 `checkpoint` 请求 | 跨队列独占屏障，排空已进入的 IO |
| 来源控制 | `linux/qemu/native.py` | `SCM_RIGHTS` 来源引用、连续范围合并、批量 QMP 绑定与退出 |
| guest | `IDAX_NATIVE_INSTALL` + `IDAX_NATIVE_HANDOFF` | 冻结校验、驻留普通 folio 转换、共享条目保留、pin 检查 |
| VM 快照 | `linux/qemu/native_memory.py` | RAM/device 保存、只读来源恢复、身份核对 |
| 实验 | `performance/scripts/native_stages.py`、`native_vm.py` | 相同负载、持久化边界、逐字节核对、PFN 并集和清理 |

## 原位封层与恢复

sealed data 沿用原有文件名、inode 和 payload offset，只在尾部追加 native index/trailer。封层完成后文件权限变为只读，restack 用只读句柄替换旧 upper 的可写句柄；旧栈退出后 inode 不再持有 write reference，满足只读文件 THP 条件。新 upper 使用独立的 `upper-代次-标识.data/index` 名称；标识由随机 UUID 产生。正常运行与恢复均关闭内容摘要。

`snapshot-N.json` 描述只读层组合；`image.json` 描述同一层组合和下一代 upper。正文、trailer、新 upper、配置文件及目录项完成同步后返回 durable。镜像结构变化时发布配置，普通文件 fsync 使用原生 data/index 同步。

重开在镜像所有权锁内检查旧配置指向的 upper：

1. 有完整 sealed trailer：将原路径纳入 lower，建立新 upper 并完成配置发布。
2. trailer 未完成：若只读权限已经落盘，先恢复 owner 写权限；从 writable index 的最高有效 payload 边界裁掉尾部未提交字节，再继续原生写入。
3. 配置已发布：按新配置打开封存层与新 upper。

native writable index 决定有效数据位置。`sealed_live_view` 从内存中的原生索引合并当前映射，复用 lower 文件引用；本地 restack 不重新读取全部 lower 索引。

## 缓存交接与成本选择

控制器在 frozen ext4 上取得 FIEMAP 布局，用 native source runs 解析完整 4 KiB 页。按来源 inode 合并相邻文件区间。native binding 映射包含目标数据的 2 MiB 包络，并裁到源文件的完整页边界；guest 条目和热记录使用实际文件数据范围。一次 `x-idax-bind-ranges` 传递多个范围。已覆盖范围复用原 binding 和 generation；只为实际引用的设备范围登记页描述。

默认策略选择至少 128 KiB 的文件。25,804 B 的 Prettier 源码保留普通缓存：它的六个完整页为 24 KiB，而一个新 2 MiB subsection 的设备页描述为 32 KiB。这个策略同时减少小文件的控制往返与描述内存。文件尾部不满一页的部分继续走普通缓存。

handoff 在 inode 和 mapping invalidate 锁内遍历指定来源范围中的驻留条目：

- 已共享条目与其 PTE 保持原引用；没有驻留页的位置保持为空。
- 普通 folio 排空 LRU 临时引用后按 64 页批次写保护文件 PTE，完成 TLB 同步，再检查 dirty/writeback、DMA pin、额外引用、mlock 和 folio order。
- 可转换的 clean order-0 folio 对应 PTE 直接改指已准备的只读来源；旧 folio 退出普通缓存，原槽安装 XArray 多索引范围。再次修改由共享到普通 folio 的 COW 路径接管。
- 被 pin、锁页或其他引用固定的页保留普通缓存，仍是后续写入与 fsync 的权威副本。

先于来源安装建立的普通 VMA 在 mmap 写锁下转换为 `VM_MIXEDMAP`。锁页 VMA 保留普通 folio；其他已有 VMA 和新建 VMA 使用同一设备页路径。已形成的匿名 `MAP_PRIVATE` 副本保留原内容。

`IDAX_NATIVE_HANDOFF_PROFILE` 在诊断开关开启时记录扫描数、保留共享数、固定页数、来源登记、PTE 写保护/替换、旧页释放、范围安装和总时间。正式性能测量关闭逐页计时。

## 来源退出与内存

共享条目和在途访问持有 source 引用；PTE/GUP 持有页引用。最后条目退出后，释放工作等待外部页引用归还，解除 binding 引用并释放范围页描述。控制器只解绑 `refs == 0` 的记录。解绑 native 来源后对该文件区间执行 `POSIX_FADV_DONTNEED`，释放无人引用的旧正文缓存。来源与设备页描述的退休任务共用每设备一条有序 workqueue，避免多个通用 worker 同时阻塞在设备/内存热插拔锁上；队列在首次共享来源安装时创建。固定两个活跃文件版本时，已失去引用的旧 binding 和描述退出；仍被 native index 使用的层文件继续承担恢复职责。

双方 guest 启用 `CONFIG_VIRTIO_BALLOON`、`CONFIG_PAGE_REPORTING`，QEMU 使用 `free-page-reporting=on,free-page-hint=on` 和独立 reporter iothread。普通 folio 释放后，父 VM 的空闲 RAM 由原生报告机制归还宿主。内存观察点等待相同的 3 秒报告窗口，等待时间单列。`page_reporting.page_reporting_order=9` 报告至少 2 MiB 的空闲块，`=0` 也报告 4 KiB 空闲块；Prettier 最终配置采用后者，双方一致。

native 服务固定 2 个 Tokio worker 和最多 4 个 blocking worker。深层 snapshot 的 lower 文件打开复用这一上限，数据 IO 继续使用 io_uring 队列。

## 完整 VM 快照

native QEMU 使用 `incremental-dax.external-sources=on`。设备 VMState 保存 PCI 状态、控制寄存器、绑定坐标、来源身份和 guest 引用计数；外部正文继续由 sealed 文件提供。保存前拒绝 writable pool 和 prepared binding。

保存流程冻结数据盘，发布对应文件系统快照，卸载实验使用的 host 9p 工具挂载，再通过 QEMU migration 保存 RAM/device 状态。RAM 文件、root qcow2、文件系统配置和来源绑定清单组成恢复记录。QEMU 的空闲页提示和报告机制决定最终停机点需要保存的 RAM。

恢复先核对来源 `(device, inode)` 与只读权限，在原 aperture offset/binding/generation 上重新绑定；随后加载 RAM/device 状态。设备的 `post_load` 再次核对全部绑定身份与坐标，匹配后恢复引用计数。加载期间保持暂停，随后按快照的合并热范围执行 `x-idax-prefault`，完成后才 `cont/thaw`。缺少或替换来源时拒绝恢复。

两个消费者由同一 RAM/device 快照和独立 writable upper 恢复。正文 PFN 按来源偏移比较；父实例和消费者的再次修改、fsync、别名读回、最终来源释放分别验证。实验配置与结果见 [映射阶段结果](../improvement/20261120-native-mapping/RESULTS.md)。

## 冻结延迟与运行配置

freeze 会对 superblock 的 percpu rwsem 取得写锁，`rcu_sync_enter` 在空闲状态等待 grace period；紧邻的第二次冻结可复用仍有效的状态。低延迟配置可使用 Linux 既有 `rcupdate.rcu_expedited=1`，用更主动的 CPU 协调换取短等待。测试对双方采用同一配置，并保留默认 RCU 的分段数据。QEMU `main-loop` 的 `thread-pool-max` 可固定阻塞 IO worker 预算；16 代部署实验采用 4。

## 冷范围、计量与文件大页

首次文件打开在 frozen 布局上解析 extent 和 native source runs；初始登记纳入冷读总时间。后续共享 fault/read 使用两个 64 字节 DMA 请求槽，分别承载当前窗口与预测窗口。访问按 64 KiB、256 KiB、2 MiB 扩大；跨来源交错跳转按同一 VM 的逻辑访问次序缩为 4 KiB。已准备位图按范围实际页数分配，拆分时继承有效位。队列由独立 mutex 保护，用户缓冲区复制在范围锁之外完成。

QEMU 验证 binding/generation/只读权限与边界，当前请求和预测请求均计入每 VM 16 MiB 上限。连续请求提交有界 `MADV_WILLNEED`，随机访问使用 `MADV_RANDOM`。宿主 KVM 的只读来源登记与 MMU notifier 配合：guest PTE 仍在而 EPT 被撤销时，来源 fault 重新准备邻页。

`file-thp=on` 在连续窗口内使用 `MADV_HUGEPAGE/MADV_COLLAPSE`。新 binding 的 GPA、HVA、文件偏移低 21 位一致；未进入连续窗口的区间使用 `MADV_NOHUGEPAGE`。封层保持 payload inode/offset，文件大页合并由宿主内核完成，合并时间与迁移字节单独计量。

`IDAX_NATIVE_RANGES` 返回共享/私有页数、范围数、singleton 数、范围对象字节和 XArray 节点字节；`IDAX_NATIVE_DUMP` 导出普通驻留区间或已准备热区间；`IDAX_NATIVE_MAPPING_STATS` 返回设备范围/来源对象、批次、准备页、预测与命中字节、固定队列大小。QMP `x-idax-query-mapping` 排空预测后返回运行期计数。

checkpoint 控制器并行提交 EPT 预建与 guest install：QEMU 在 vCPU 1 上持有 binding 引用、释放 BQL 后执行文件准备与 KVM ioctl，guest 在 vCPU 0 完成驻留交接。两个任务均完成后控制器返回，随后 thaw。分段记录各自工作时间、重叠时间和实际墙钟时间。
