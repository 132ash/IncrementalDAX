# 文件访问、私有写入与同步

IDAX 将普通 folio 与共享范围放在同一 inode 的缓存索引中。普通页保存本 VM 的当前内容，共享范围指向不可变封存来源。两者使用同一套 ext4 文件语义。

## 读取与 mmap

| 当前状态 | read/pread | mmap | 写入 |
| --- | --- | --- | --- |
| 普通 folio 已驻留 | 从普通页复制 | 映射普通页 | 修改原页，进入 dirty/writeback |
| 共享范围已安装 | 从来源复制 | 建立只读来源 PTE | 将修改页转为普通 folio |
| 空槽，有适用封存来源 | 按需解析；使用短期窗口或安装共享范围 | 缺页时解析并安装范围 | 沿私有路径写入 |
| 空槽，无适用来源 | ext4 块读进入普通缓存 | 普通文件缺页 | ext4 普通写入 |

文件偏移先经 ext4 映射，再查[共享块索引](SOURCE-CATALOG.md)。安装只填空槽，并排除本代修改范围。设备页准备后再次核对 inode 代次、根状态、修改范围及回收序号，保证并发写入和回收后的内容一致。

PTE 是应用虚拟地址到 guest 物理地址的映射；EPT 是 KVM 到宿主物理页的映射。来源正文已驻留时，新 VM 仍需建立自己的 EPT。

## 小文件 read 与紧凑 mmap 窗口

小于 512 KiB 的文件，在单一来源完整覆盖、没有普通页或已有共享条目、请求范围未被修改时，可通过短期来源窗口直接复制到应用缓冲区。这条 read 路径不安装长期设备页描述。复制期间持有来源引用；复制到用户缓冲区时释放 mapping、catalog 和设备锁，允许用户缺页重入。

mmap 必须长期维持页身份。IDAX 在设备 aperture 顶部预留 1 GiB 地址空间，以 4 KiB 为单位为分散范围分配紧凑别名；实际使用范围才建立设备页描述。稠密连续来源沿用线性位置。窗口同时记录原始来源坐标和代次，PTE、GUP pin 及在途引用退出后才能复用槽位。

分散七 VM 机制实验中，mmap 描述由每 VM 40 MiB 降到 0.5 MiB。冷 mmap 的 guest CPU 增加约 874 ms，完整观察区间 CPU 下降 37.45%；二者分别计量 guest 访问和整场创建、等待、回收工作。详见[总体性能](PERFORMANCE.md)。

## 尾页、范围与来源预读

当前资格门槛 `min_native_bytes=0`，其中 `tail_full_page_files=true` 将块索引共享文件的最小长度设为 4 KiB。文件不足 4 KiB 时使用普通缓存。较大文件的有效尾部可通过短期 read 复制；mmap 尾页按有效长度填充，EOF 后清零，保持普通页语义。

空洞、未封存写入、不能直接映射的拼接或对齐范围使用普通路径。read 的短期窗口按请求长度准备；mmap 使用缺页与连续访问提示。来源大页策略的密度阈值为 64 KiB，减少 EPT 与 I/O 次数，同时可能带入邻近内容。来源正文驻留、设备描述和虚拟覆盖分别计量。

## 首次写入和别名一致性

首次修改共享页时，IDAX 为当前 VM 建立普通 4 KiB folio。部分页写保留未修改字节，整页覆盖直接填入新内容；共享范围按需拆分，已有共享文件映射撤销或改指私有页。后续写入复用普通 folio。

同一文件的 read、pwrite 和多个 `MAP_SHARED` 别名看到一致内容。已经产生的 `MAP_PRIVATE` 匿名副本保留原版本。其他 VM 继续访问原封存来源。批量写保护、TLB 同步与别名更新减少逐页往返，已有 mmap 的首次大范围覆盖仍需页分配和映射转换。

buffered write、shared mmap 写、direct write、大小变化与 fallocate 均记录变化。修改覆盖独立于脏页状态保存，后台写回和回收后仍然有效。截短、打洞、删除重建会撤销旧覆盖并更新 inode 代次和解析状态。

## 写回与持久同步

私有页经 ext4、virtio-blk 和 ublk 写入当前 VM 的 OverlayBD upper。普通 fsync 包含文件写回、ext4 日志和后端 data/index 同步。后端普通 I/O 持共享屏障，FLUSH、FUA 与 checkpoint 持独占屏障，等待此前 I/O 完成，再同步持久文件。

IDAX 与 OverlayBD 比较均使用正文 Direct I/O，并检查 data FD 的 `O_DIRECT`。共享映射使用宿主文件缓存作为共同正文；块路径使用 Direct I/O，避免额外的后端正文缓存。持久化错误返回调用者。

## 引用与退出

共享范围、PTE/GUP 和短期 read 分别持有相应引用。退出后，设备有序队列释放来源及页描述，控制器回收零引用绑定。磁盘正文是否可删除由活跃版本和保留切点共同决定，见[checkpoint 生命周期](NATIVE-CHECKPOINT.md)。

源码：[native_cache.c](../../idaxfs/linux/idax/native_cache.c)、[native_short_read.inc](../../idaxfs/linux/idax/native_short_read.inc)、[native_window.inc](../../idaxfs/linux/idax/native_window.inc)、[native_tail.inc](../../idaxfs/linux/idax/native_tail.inc)。
