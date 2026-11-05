# 存储、索引与后台准备

## 层与视图

同一个持久 store 分配稳定的 layer ID。数据来源包括本地文件、OverlayBD 层和需要准备的远程或压缩来源。视图用逻辑字节范围指向 `(layer ID, offset)`，ZERO 项表示全零数据。

持久索引采用 radix 树：将地址拆成若干段，逐段选择子节点。当前候选索引以 256 KiB chunk 为叶，每个 chunk 覆盖 64 个 4 KiB 页，内部按来源区间定位页；旧页级格式在首次准备时转换。新视图复用旧树未变化的节点，只为发生变化的路径追加节点和新根。

ViewHandle 持有随索引子树共享的租约树。租约用于保持来源存活；pin 操作沿新路径建立引用，遇到已有租约的子树即停止遍历。叶节点持有层文件租约，最后一个持有者退出后释放。ViewIndex 仅描述地址映射，来源生命周期由 ViewHandle 管理。

打开索引时通过只读 mmap 加载。guest 通过初始视图和当前 chunk 目录查询，根切换后直接定位最新来源；宿主运行时表在解冻后应用本次发布的映射 delta。

关键代码：[catalog.rs](../../src/catalog.rs)、[index_store.rs](../../src/index_store.rs)、[view.rs](../../src/view.rs)、[repository.rs](../../src/repository.rs)、[runtime_table.py](../../linux/qemu/runtime_table.py)。

## 私有 upper 与封层

OverlayBD upper 使用 Hybrid 稳定槽布局：首次修改建立逻辑页与文件内物理槽的映射，随后覆写、全零写和设备 discard 均复用槽位。discard 是块设备的丢弃范围请求，此路径用槽内写零处理。新页更新 OverlayBD 的 LSMT 逻辑区间索引，该索引保存逻辑地址到文件位置的对应关系；连续物理地址合并为范围。

每个 epoch 保存 256 KiB chunk 的精确成员位图、物理子区间和最新布局版本。epoch 是两次 checkpoint 之间的一代可写生命周期。`layout_revision` 仅随新成员或槽位变化推进，数据写入与持久化由独立序号记账。后台 staging 消费布局增量，稳定覆盖沿用已确认的描述。

catalog 为 upper 预留 layer ID 和来源租约，worker 将变化 chunk 的索引节点预写到持久文件。候选根和增量目录由小型根记录连接，普通视图打开要求来源已经封存。最终 seal 核对布局版本和数据 fence，返回身份与 EOF；发布使用已经持久化的节点。完整范围 manifest 在解冻后导出。

seal 将当前 upper 原文件转成只读层，保持 inode 与有效数据位置。inode 是文件在宿主文件系统中的身份；保留它使已经缓存的数据继续可共享。新 epoch 使用新的 upper。

代码：[overlay_upper.rs](../../src/overlay_upper.rs)、[idax-overlaybd.rs](../../src/bin/idax-overlaybd.rs)、[prepared.rs](../../src/prepared.rs)、[export.rs](../../src/export.rs)。

## 准备和生命周期

本地完整页直接复用。需要解压、远程下载或跨来源拼接时，后台先生成完整共享页，再完成“数据就绪 → VM 绑定 → 来源代次确认”。同一不可变来源合并准备任务；队列和 worker 数量有界。

未准备完成的读取返回 `EAGAIN`，相应 mmap 缺页返回 `SIGBUS`；控制器完成准备并提交 READY 后重试。READY 会核对来源和代次，已私有化的页保持私有状态。

视图、导出对象、运行实例、准备任务和活跃绑定持有来源引用。最后一个引用释放后，GC 回收对应对象。GC 即垃圾回收。导出视图按层保留文件租约，租约通过文件锁维持来源存活。

代码：[sources.rs](../../src/sources.rs)、[background.rs](../../src/background.rs)、[shared_pages.rs](../../src/shared_pages.rs)、[ready.c](../../linux/idax/ready.c)。

常驻 storage worker 默认启用。保存报告 `save_detail.pin` 的访问节点、复用子树和新开层数，并分别计量 pin、索引追加、索引 fsync、目录同步及根发布。每次根发布前同步节点文件与父目录，重试沿用相同顺序。
