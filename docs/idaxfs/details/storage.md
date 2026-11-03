# 存储、索引与后台准备

## 层与视图

同一个持久 store 分配稳定的 layer ID。数据来源包括本地文件、OverlayBD 层和需要准备的远程或压缩来源。视图用逻辑字节范围指向 `(layer ID, offset)`，ZERO 项表示全零数据。

持久索引采用 radix 树：将地址拆成若干段，逐段选择子节点。新视图复用旧树未变化的节点，只为发生变化的路径追加节点和新根。进程内的 ViewHandle 还拥有一棵随 radix 子树共享的租约树。pin 只沿新路径建立所有权，遇到已有租约的未变化子树即停止遍历；叶节点持有层文件租约，最后一个持有者退出后释放。节点只缓存弱引用，因此裸 ViewIndex 不阻止 GC，改变路径也不会延长已替换层的生命周期。

打开索引时通过只读 mmap 加载；运行时用基础映射加稀疏覆盖表应用新 delta。delta 是一次发布所新增的映射。

关键代码：[catalog.rs](../../src/catalog.rs)、[index_store.rs](../../src/index_store.rs)、[view.rs](../../src/view.rs)、[repository.rs](../../src/repository.rs)、[runtime_table.py](../../linux/qemu/runtime_table.py)。

## 私有 upper 与封层

OverlayBD upper 使用 Hybrid 稳定槽布局。第一次分配时建立逻辑页与物理槽的映射；后续 DATA 覆写复用该槽，并合并物理连续的写入。ZERO 转换和新分配通过 OverlayBD 的 LSMT 索引更新，LSMT 是 OverlayBD 保存逻辑区间到数据位置映射的格式。

后端控制通道可使用紧凑回执编码：epoch 身份只传一次，每页传逻辑位置、物理槽、分配代次与写入序号；旧客户端和磁盘恢复格式不变。

后端为每次写入产生 receipt（写入回执），记录逻辑页、物理偏移、序号和所属 epoch。epoch 是两次 checkpoint 之间的一轮可写生命周期。相同逻辑页的重复写入合并为最新回执，封层使用完整的最新集合。

seal 将当前 upper 原文件转成只读层，保持 inode 与有效数据位置。inode 是文件在宿主文件系统中的身份；保留它使已经缓存的数据继续可共享。新 epoch 使用新的 upper。

代码：[overlay_upper.rs](../../src/overlay_upper.rs)、[idax-overlaybd.rs](../../src/bin/idax-overlaybd.rs)、[export.rs](../../src/export.rs)。

## 准备和生命周期

本地完整页直接复用。需要解压、远程下载或跨来源拼接时，后台先生成完整共享页，再完成“数据就绪 → VM 绑定 → 来源代次确认”。同一不可变来源合并准备任务；队列和 worker 数量有界。

未准备完成的读取返回 `EAGAIN`，相应 mmap 缺页返回 `SIGBUS`；控制器完成准备并提交 READY 后重试。READY 会核对来源和代次，已私有化的页保持私有状态。

视图、导出对象、运行实例、准备任务和活跃绑定持有来源引用。最后一个引用释放后，GC 回收对应对象。GC 即垃圾回收。导出视图按层保留文件租约，租约通过文件锁维持来源存活。

代码：[sources.rs](../../src/sources.rs)、[background.rs](../../src/background.rs)、[shared_pages.rs](../../src/shared_pages.rs)、[ready.c](../../linux/idax/ready.c)。

常驻 storage worker 默认启用。保存报告 `save_detail.pin` 的访问节点、复用子树和新开层数，并分别计量 pin、索引追加、索引 fsync、目录同步及根发布。节点文件与父目录在根发布前同步；即使文件已经存在，也保留目录同步，以覆盖此前创建后目录同步失败的重试。
