# 文件访问、私有写入与同步

## 1. 文件页如何选择来源

同一 inode 的缓存索引中同时容纳普通 folio 与共享范围。连续共享页采用范围表示，首次写入或布局变化时再拆分所需部分。

| 状态 | read/pread | mmap | 写入 |
| --- | --- | --- | --- |
| 普通 folio 已驻留 | 从 folio 复制 | 映射 folio | 修改现有 folio，标记 dirty |
| 共享范围已安装 | 从宿主来源复制 | 安装只读来源 PTE | 建立普通 folio，移除该页共享条目 |
| 空槽，有适用来源 | 激活本次请求范围 | 缺页时激活相邻窗口 | 按写入范围转为普通路径 |
| 空槽，无适用来源 | ext4 块读进入缓存 | 普通文件缺页 | ext4 普通写入 |

PTE 是 guest 应用页表项；EPT 是 KVM 将 guest 物理地址映射到宿主物理地址的页表。准备来源、安装 PTE、建立 EPT 是不同工作。正文可能已热而映射仍需建立。

## 2. 在线安装与并发

清单以 inode 编号和代次查询来源。read 按偏移和长度激活范围，mmap 在实际缺页时激活窗口；仅打开文件不会读入全部正文。安装只填空槽，并排除本代修改范围；已有普通 folio 保持当前内容。

设备页登记在文件布局锁和清单锁之外完成。登记后重新核对清单代次、inode 代次、修改范围及回收序号，再发布条目；状态变化时重新准备。回收使安装代次失效，下次访问可按封存清单重新共享。

主要锁关系为文件布局失效锁、清单锁、`i_pages` 索引锁；页表更新使用 VMA/PTE 锁。跨相邻条目的 fault-around 对后续条目使用 trylock，竞争时缩小映射范围。用户缓冲区复制放在范围锁之外，允许目标缓冲区正常缺页。

## 3. 顺序、稀疏和重复读取

当前性能配置分别控制四个粒度：

| 工作 | 当前方式 |
| --- | --- |
| guest 文件页 | 4 KiB；完整对齐页才能直接共享 |
| guest PTE 安装 | 对齐的 16 页窗口，跳过已有 PTE 和私有页，可跨相邻条目 |
| 宿主来源提示 | 新 mmap 窗口从 64 KiB 起步，确认连续后最多扩展到 8 MiB；read 使用已知长度 |
| 来源大页 | 自适应策略在提示达到 64 KiB 时允许文件 THP，按来源边界裁剪 |

实际需求通过 KVM 文件缺页取得正文；来源提示控制预读和大页。成功的策略确认按 binding/代次缓存，完整 VM 恢复后更新策略 epoch。协议保留两个 64 B 请求槽及显式准备接口，fanout 和恢复可批量预建热范围。

多个 guest 文件可能位于同一封存 data 文件。宿主按来源偏移取页，2 MiB 大页可能包含邻近文件。扩大窗口能减少 I/O 与 EPT 成本，也会扩大驻留；当前稀疏测试实际请求 4 MiB，IDAX 来源驻留达到 272 MiB。取舍见[内存与 I/O](MEMORY-IO-ANALYSIS.md)。

## 4. 首次写入和别名一致性

首次修改共享页时，为当前 VM 建立普通 folio。部分页写先保留未修改字节；对齐整页覆盖直接填入新数据。范围条目按需拆分，已有共享文件映射撤销或更新到私有页，随后使用 Linux dirty/writeback 状态。

同文件的 read、pwrite 和多个 `MAP_SHARED` 别名看到一致内容。已经产生的 `MAP_PRIVATE` 匿名副本保留其版本。其他 VM 继续指向原封存来源；本 VM 后续写入复用普通 folio。

连续覆盖按最多 64 页合并映射撤销；全部私有化后的映射复用普通 folio fault-around。大范围已有 mmap 的首次覆盖仍有逐页分配、范围拆分、ext4 写入及 TLB 同步成本。最近的专门大写集数据来自较早版本，补测安排见[实验计划](../performance/PLAN.md)。

## 5. 修改记录、截断与回收

buffered write、shared mmap 写、direct write、大小变化和 fallocate 均记录变化 inode；删除留下退出记录。记录与脏页状态分开保存，后台写回或回收后 checkpoint 仍能找到本代变化。

当前每个 inode 用最小/最大位置概括修改范围，checkpoint 对变化 inode 查询布局。截断、打洞和重建撤销旧来源覆盖；空 extent 增量表示旧共享范围退出。

文件尾部不足一页、空洞、ZERO、跨来源拼接或未满足对齐条件的页使用普通文件语义。当前性能配置中，未训练且小于 512 KiB 的文件走普通缓存；训练记录中的小文件可以共享其合格整页。

## 6. 写回与持久同步

私有页由 ext4 写回，经 virtio-blk、ublk 送到本 VM 的 OverlayBD LogStructured upper。正常 fsync 包含文件写回、ext4 日志及后端 data/index 持久化。

后端普通 read/write/discard 持共享屏障；FLUSH、FUA 与 checkpoint 持独占屏障，等待已进入的 I/O 完成，再同步数据与索引。同步错误返回调用者。实验双方均声明 volatile cache，并检查 data FD 的 `O_DIRECT` 标志。

块路径的 Direct I/O 避免另存一份后端正文缓存；共享映射使用宿主文件缓存作为共同正文。QEMU 的 `cache=none` 描述设备传输配置，后端实际打开方式另行检查。

## 7. 来源引用和退出

| 资源 | 存活条件 |
| --- | --- |
| 清单来源引用 | 文件版本仍可见或恢复记录仍需要它 |
| 活跃共享范围 | 缓存条目或在途访问仍引用它 |
| 设备页描述 | 已登记范围及 PTE/GUP 页引用尚未退出 |
| QEMU binding / 来源 FD | guest 引用或在途准备请求仍存在 |

引用退出后，每设备有序队列释放来源与页描述；checkpoint 后控制器回收零引用 binding。完整 VM 退出检查登记页归零。封存层能否删除还取决于镜像和保留快照的依赖，见[生命周期](NATIVE-CHECKPOINT.md#6-资源回收与历史版本)。

源码：[native_cache.c](../linux/idax/native_cache.c)、[native_catalog.inc](../linux/idax/native_catalog.inc)、[page_map.c](../linux/idax/page_map.c)、[native 服务](../src/bin/support/native.rs)。
