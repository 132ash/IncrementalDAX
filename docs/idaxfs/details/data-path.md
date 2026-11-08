# 读写、并发与回收

## 读写热路径

ext4 先将文件偏移解析为逻辑块。文件缓存保存已经解析的范围；每 CPU 提示保存最近的文件和 chunk，chunk 是连续 64 个逻辑页组成的状态块。提示键包含 upper 身份、代次、inode 和 cookie，cookie 用于区分被回收后重用的对象。

单个 4 KiB 页内的命中直接进入查询、内容加锁和复制。跨页请求按最多 64 页一批复用元数据查询与锁。共享来源使用可检测机器检查错误的复制；私有页先尝试 nofault 复制，即遇到用户缓冲缺页时返回短复制而不在锁内处理缺页。需要处理缺页或映射别名时，先在锁内取得页快照，再解锁复制到用户空间。

前台批处理在本次系统调用内合并连续页，默认单页命中直接走短路径。批次上限对照与锁开销采样见[第 13 轮排查](../../performance/13-checkpoint-batching/DIAGNOSIS.md#2-单线程是否被-batch-拖慢)。

私有覆盖写复用已分配 folio。完整页写入直接覆盖；部分页首次写入先读取旧来源。已分配且未扩展的覆盖写取得共享 inode 锁，驻留模式下已建立 mmap 的文件也可命中缓存。时间戳、i_version 或安全位需要更新时，进入短时互斥锁并重新检查；i_version 是 inode 的修改版本计数。

第 17 轮让 Q 的重复写保留共享映射，首次 P→Q 更新当前文件的共享别名。锁序和错误边界见[映射衔接](../../performance/17-inplace-dax-seal/docs/details/MAPPINGS.md)。

第 19 轮把首次私有化合并为一次状态转换。完整新页先执行 nofault 输入复制，随后以 release/acquire 发布私有指针，使读者取得完整初始化的数据；输入缺页时回到映射锁外暂存。连续写入最多 64 页共用锁和 VMA 遍历，VMA 是进程中的虚拟地址区间。显式范围准备可提前分配目标池物理页、描述符和映射登记项，实际写入再复制文件正文和替换 PTE。细节见[首次私有化](../../performance/19-write-path/docs/details/WRITE_TRANSITION.md)和[目标池准备](../../performance/19-write-path/docs/details/RANGE_PREPARATION.md)。

第 20 轮让待用描述符提前持有页引用，并直接指向匹配的文件登记候选。实际写入转交引用、激活登记，将已有 DAX 索引原位转为借用 upper 引用的私有条目。每个 VMA 批次统一刷新 TLB 后释放旧 PTE 引用；回收与封存先清理匹配的私有条目。准备支持取消和消费统计，见[待用对象](../../performance/20-write-transition/docs/details/PREPARED_PAGES.md)及[索引与页表](../../performance/20-write-transition/docs/details/DAX_TRANSITION.md)。

## checkpoint 后的读取

共享查询先检查当前 chunk 的成员位图，再查初始视图；连续读取在 chunk 边界和下一覆盖成员处截断。chunk 根直接指向当前来源，读取不沿历史 checkpoint 链回溯。

范围交接切换到新 upper 后，旧缓存进入退休队列。原 RAM 路径在切分时撤销文件映射，首次读取按新根建立共享映射。`--inplace-seal` 路径写保护原页，来源索引接管同一设备页，已有映射继续有效。两条路径的首次写入均在新 epoch 执行 COW。

文件偏移缓存与每 CPU 提示包含 upper 身份和代次，避免命中退休缓存。旧 upper、绑定与 chunk 引用在解冻后释放，最多保留一代退休 upper。池页另由页引用和绑定持有，封存区间可以跨越多个 epoch；分配和生命周期见[同页封存](../../performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md)。

## 同步关系

| 锁或状态 | 保护对象 |
| --- | --- |
| 16 个 CPU 分片读锁 | 缓存元数据生命周期；访问固定持有进入时的分片 |
| 每逻辑 chunk 的读写自旋锁 | 有界 nofault 复制期间的页内容；文件别名使用同一把锁 |
| upper 写入口 | 串行化私有化和元数据变更；已有页修改与回收排空分片读者，完整新页使用 release/acquire 发布 |
| fault gate | 缺页安装与映射撤销之间的顺序 |
| 写回串行器 | 快照、BIO 提交和完成的顺序；不覆盖设备 FLUSH 等待 |
| 持久化串行器 | 合并已完成数据的 FLUSH fence，数据写回可继续推进 |
| 页修改序号 | 判断 I/O 完成后该页是否又被修改 |

内容锁默认使用读写自旋锁，临界区内进行有界 nofault 复制；故障缓冲快照使用非睡眠分配，处理用户缺页前释放内容锁和缓存 gate。cache gate 是保护缓存生命周期的分片锁集合，fault gate 是协调缺页与映射撤销的读写锁。`upper.range_spin=0` 切换为原读写信号量。状态块用专用 slab 分配，锁独占缓存行；slab 是 Linux 按对象类型复用内存的分配器。

## 写回和 fsync

后台按脏页积压与上一批完成速率选择 256～8,192 页预算，目标为约 20 ms I/O。普通状态按 `upper.background_mib_per_sec`（默认 64 MiB/s）限制批次大小并延后下一批，避免反复复制热写页、抢占前台缓存锁。脏页达到容量的 50% 时转为设备速率排空，降至 25% 后恢复限速；高水位积压时 1 ms 重调度，空闲或错误时退避 100 ms。批次重复变脏比例采用平滑统计，达到 10% 时普通速率降为四分之一，高水位仍可越过限速。fsync、压力写回和 checkpoint 不受该速率限制。预算与映射回收候选量分开。`upper.background_enabled=0` 仅用于关闭后台数据写回的对照实验，压力写回与显式同步仍保留。

写回的候选页选择同时取得 upper 元数据锁和 XArray 锁，协调并发缓存写入的脏标记变化，并跳过尚未激活的准备描述符。XArray 是按页号索引状态的内核容器。快照和完成状态更新排空 cache gate。每批捕获最多 64 个脏页快照，在默认 4,096 页窗口内提交多个 BIO；完成一批后补充该批，其余请求继续在途。连续物理区间合并提交。成功且修改序号仍匹配的页清除脏标记，重新写入过的页继续保持脏状态。

可写 mmap 页先写保护 PTE，再捕获快照。PTE 是 CPU 页表中的映射项。文件系统冻结完成并排空块 I/O 队列后复用同一并发窗口，直接引用当前数据 folio，省去页快照复制。BIO 是提交给块设备的一组 I/O；部分 BIO 失败时仍统计成功提交的页，并保留设备错误供后续同步报告。分配失败的页保留原状态以便重试。

ext4 的普通文件 fsync 通过 iomap（文件偏移到设备范围的映射）解析请求范围，在共享 inode 锁下提交该范围的脏数据，再完成 ext4 日志事务，最后确认持久化 fence。fence 是持久化进度标记，日志或块设备已经发出的屏障可以复用。硬链接使用相同 inode。块设备屏障、syncfs 和 checkpoint 使用全 upper 刷脏路径，日志屏障因此可能连带刷出其他文件。

设备 FLUSH 使用独立互斥锁。等待者记录目标完成字节数，已有 fence 覆盖目标时复用它；否则在已完成数据上建立新 fence。FLUSH 等待期间释放缓存锁和写回串行器。后台写回完成表示数据已提交到后端，FLUSH 完成表示这些数据已持久化。

宿主按协议顺序批量处理已完整到达的 NBD 请求。单请求上限 32 MiB，批次最多 32 个请求、预算 1 MiB。收集使用非阻塞检查，没有下一个完整请求时立即处理当前批次。FLUSH/FUA 在数据、索引和恢复状态持久化后完成；FUA 表示本次写入要求持久化后返回。

## 私有页回收

folio 驻留量受实例预算控制，页描述符和状态块随 epoch 与访问范围保留。干净且无映射引用的页可直接淘汰；脏页先写回，再按修改序号释放。后续访问从活动 upper 重载。

VMA 关闭后将 inode、范围和时间加入候选队列，相邻范围合并。后台按水位和候选量处理；队列满时轮转扫描映射表。回收顺序为 `fault gate → mapping_lock → upper`。所有 PTE、在途访问和额外页引用退出后，清除保留状态并释放 folio。

truncate、打洞和逻辑块重用时，新旧 PFN 分别登记。PFN 是物理页编号；pipe 或固定页引用仍可持有旧 PFN，引用结束后再回收。映射登记成功后才提交保留状态，登记失败释放临时引用。

实现：[upper.c](../../linux/idax/upper.c)、[handoff.c](../../linux/idax/handoff.c)、[Linux 补丁](../../linux/patches/)。

`IDAX_WRITEBACK_STATS`（ioctl 19）按 epoch 提供 background/fsync/pressure/checkpoint 的轮次、提交/完成页、重新变脏页、错误、等待/工作时间，以及脏页数、最老年龄、在途页和写保护成本。`completed_sequence` 与 `durable_sequence` 记录本 epoch 的页写完成次数；实验在批次边界更新计数，每秒采样。fsync 来源还包含非 checkpoint 的块设备屏障。`wait_ns` 从进入该来源的工作开始计量，包含锁等待及回收等准备时间。

第 18 轮增加 ublk 传输及有界后台提前写出；FLUSH 继续同步数据、索引和恢复记录。路径、计时与 P→Q 依赖见[写回与同步](../../performance/18-checkpoint-pipeline/docs/details/SYNC.md)。
