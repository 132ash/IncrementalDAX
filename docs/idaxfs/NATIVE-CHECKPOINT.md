# Native checkpoint 与 VM 恢复

## 数据路径

native 模式使用普通 ext4、Linux page cache 与 OverlayBD LogStructured upper。文件写回、journal、FLUSH/FUA 共用 native data/index 持久化路径。checkpoint 在冻结文件系统后封存 upper，使驻留文件页能够引用同一 sealed inode 的正文。

```text
应用停止写入 → ext4 freeze/写回 → native checkpoint
→ 原位 seal + data/index sync → 创建独立名称的新 upper
→ 持久发布快照配置与当前 image.json
→ 来源解析/批量绑定 → 驻留缓存交接 → thaw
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

sealed data 沿用原有文件名、inode 和 payload offset，只在尾部追加 native index/trailer。封层完成后文件权限变为只读。新 upper 使用独立的 `upper-代次-标识.data/index` 名称；标识由随机 UUID 产生。正常运行与恢复均关闭内容摘要。

`snapshot-N.json` 描述只读层组合；`image.json` 描述同一层组合和下一代 upper。正文、trailer、新 upper、配置文件及目录项完成同步后返回 durable。镜像结构变化时发布配置，普通文件 fsync 使用原生 data/index 同步。

重开在镜像所有权锁内检查旧配置指向的 upper：

1. 有完整 sealed trailer：将原路径纳入 lower，建立新 upper 并完成配置发布。
2. trailer 未完成：若只读权限已经落盘，先恢复 owner 写权限；从 writable index 的最高有效 payload 边界裁掉尾部未提交字节，再继续原生写入。
3. 配置已发布：按新配置打开封存层与新 upper。

native writable index 决定有效数据位置。`sealed_live_view` 从内存中的原生索引合并当前映射，复用 lower 文件引用；本地 restack 不重新读取全部 lower 索引。

## 缓存交接与成本选择

控制器在 frozen ext4 上取得 FIEMAP 布局，用 native source runs 解析完整 4 KiB 页。按来源 inode 合并相邻文件区间，一次 `x-idax-bind-ranges` 传递多个范围。已覆盖范围复用原 binding 和 generation；只为实际引用的设备范围登记页描述。

默认策略选择至少 128 KiB 的文件。25,804 B 的 Prettier 源码保留普通缓存：它的六个完整页为 24 KiB，而一个新 2 MiB subsection 的设备页描述为 32 KiB。这个策略同时减少小文件的控制往返与描述内存。文件尾部不满一页的部分继续走普通缓存。

handoff 在 inode 和 mapping invalidate 锁内遍历指定来源范围中的驻留条目：

- 已共享条目与其 PTE 保持原引用；没有驻留页的位置保持为空。
- 普通 folio 排空 LRU 临时引用后撤销文件 PTE，检查 dirty/writeback、DMA pin、额外引用、mlock 和 folio order。
- 可转换的 clean order-0 folio 退出普通缓存，原槽安装 sealed 来源条目。后续读 fault 安装只读来源；再次修改由 P2 普通 folio COW 路径接管。
- 被 pin、锁页或其他引用固定的页保留普通缓存，仍是后续写入与 fsync 的权威副本。

先于首次来源安装建立的普通 VMA 沿用 P2 的普通 fault/锁页路径。来源安装后建立的 `VM_MIXEDMAP` VMA 可直接使用设备页。已形成的匿名 `MAP_PRIVATE` 副本保留原内容。

`IDAX_NATIVE_HANDOFF_PROFILE` 在诊断开关开启时记录扫描数、保留共享数、固定页数、来源登记、PTE 撤销、缓存失效、条目安装和总时间。正式性能测量关闭逐页计时。

## 来源退出与内存

共享条目和在途访问持有 source 引用；PTE/GUP 持有页引用。最后条目退出后，释放工作等待外部页引用归还，解除 binding 引用并释放范围页描述。控制器只解绑 `refs == 0` 的记录。来源与设备页描述的退休任务共用每设备一条有序 workqueue，避免多个通用 worker 同时阻塞在设备/内存热插拔锁上；队列在首次共享来源安装时创建。固定两个活跃文件版本时，已失去引用的旧 binding 和描述退出；仍被 native index 使用的层文件继续承担恢复职责。

双方 guest 启用 `CONFIG_VIRTIO_BALLOON`、`CONFIG_PAGE_REPORTING`，QEMU 使用 `free-page-reporting=on,free-page-hint=on` 和独立 reporter iothread。普通 folio 释放后，父 VM 的空闲 RAM 由原生报告机制归还宿主。内存观察点等待相同的 3 秒报告窗口，等待时间单列。`page_reporting.page_reporting_order=9` 报告至少 2 MiB 的空闲块，`=0` 也报告 4 KiB 空闲块；Prettier 最终配置采用后者，双方一致。

native 服务固定 2 个 Tokio worker 和最多 4 个 blocking worker。深层 snapshot 的 lower 文件打开复用这一上限，数据 IO 继续使用 io_uring 队列。

## 完整 VM 快照

native QEMU 使用 `incremental-dax.external-sources=on`。设备 VMState 保存 PCI 状态、控制寄存器、绑定坐标、来源身份和 guest 引用计数；外部正文继续由 sealed 文件提供。保存前拒绝 writable pool 和 prepared binding。

保存流程冻结数据盘，发布对应文件系统快照，卸载实验使用的 host 9p 工具挂载，再通过 QEMU migration 保存 RAM/device 状态。RAM 文件、root qcow2、文件系统配置和来源绑定清单组成恢复记录。QEMU 的空闲页提示和报告机制决定最终停机点需要保存的 RAM。

恢复先核对来源 `(device, inode)` 与只读权限，在原 aperture offset/binding/generation 上重新绑定；随后加载 RAM/device 状态。设备的 `post_load` 再次核对全部绑定身份与坐标，匹配后恢复引用计数。缺少或替换来源时拒绝恢复。

两个消费者由同一 RAM/device 快照和独立 writable upper 恢复。正文 PFN 按来源偏移比较；父实例和消费者的再次修改、fsync、别名读回、最终来源释放分别验证。实验配置与结果见 [native 阶段结果](../improvement/20261112-overlaybd-native/RESULTS.md)。

## 冻结延迟与运行配置

freeze 会对 superblock 的 percpu rwsem 取得写锁，`rcu_sync_enter` 在空闲状态等待 grace period；紧邻的第二次冻结可复用仍有效的状态。低延迟配置可使用 Linux 既有 `rcupdate.rcu_expedited=1`，用更主动的 CPU 协调换取短等待。测试对双方采用同一配置，并保留默认 RCU 的分段数据。QEMU `main-loop` 的 `thread-pool-max` 可固定阻塞 IO worker 预算；16 代部署实验采用 4。
