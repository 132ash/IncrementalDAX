# 实现架构

本文先介绍 native P1–P4 入口，再保留 P20 及三轮内存、读写优化后的池实现记录。

## native P1–P4

`idax-overlaybd native-*` 使用普通 ext4 与 OverlayBD 原生 LogStructured data/index。P2 将不可变来源条目放入同一 inode 的 `mapping->i_pages`，第一次修改后由普通私有 folio 接管缓存所有权、dirty/writeback 与回收。只读来源按 native index 的连续 run 解析，经 `SCM_RIGHTS` 传递文件引用；来源设备页采用独立 owner 引用，在来源与 PTE/GUP 引用退出、最后 put 完成后撤销登记。

已有映射通过原生 VMA 树处理；连续完整覆盖按 256 KiB 批量撤销映射，全部私有化后以 64 页 fault-around 恢复驻留 folio。实现细节见 [native 设计](../improvement/20261112-overlaybd-native/DESIGN.md)，检查入口见 [E2](../improvement/20261112-overlaybd-native/TESTING.md#e2-共享与首次-cow)。

G2 在 `schedutil` 主配置下完成，E2、规定的 E1 私有热读/同步回归与 KASAN/lockdep 检查通过。完整 E1 扩展回归和 governor 敏感性中的未达标项见[阶段结果](../improvement/20261112-overlaybd-native/RESULTS.md)。P3 用原 upper inode 原位 seal、native index 复用与持久配置发布完成 checkpoint；缓存交接保留未变化的共享条目，并将驻留 clean folio 转为 sealed 来源。P4 按实际来源登记/释放描述，使用 free-page reporting 归还空闲 RAM，通过 QEMU VMState 保存和校验外部来源绑定。详细语义见 [原生 checkpoint 与完整 VM 恢复](NATIVE-CHECKPOINT.md)。以下各节记录历史池路径。

## 历史池实现：职责和数据路径

ext4 提供路径、权限、目录、inode 和日志语义。IDAX 维护逻辑块来源、当前私有页及跨实例共享。宿主运行 QEMU、IDAX 存储服务和 checkpoint 控制器。

**层**是不可变的数据来源；**视图**把逻辑块映射为层内偏移；**epoch** 是两次 checkpoint 之间的一代。guest 的 `idax_upper` 管理私有页，宿主的 `OverlayUpper` 管理持久 upper 文件。每个 VM、每个 epoch 另有一个 tmpfs 可写池。

```mermaid
flowchart LR
    App[read / write / mmap] --> FS[ext4]
    FS --> Lookup[IDAX 来源和私有状态]
    Lookup --> Shared[不可变层的宿主共享页]
    Lookup --> Pool[本 VM 本代 tmpfs 池]
    Pool --> Snapshot[guest 写回快照]
    Snapshot --> Block[virtio-blk / ublk]
    Block --> Upper[OverlayBD upper 文件缓存]
    Upper --> Disk[持久存储]
    Pool --> Seal[checkpoint 封存为只读来源]
```

多个 QEMU 对同一个层文件 inode 的同一偏移建立共享映射，guest DAX 页因而引用同一宿主物理页。普通 `read` 复制到应用缓冲区，`mmap` 直接安装来源页；应用自己的匿名缓冲仍由各 VM 分别持有。KSM 在对照实验中关闭。

## 读写、准备与私有化

文件缓存按 inode、文件页号及布局版本保存设备逻辑页。每个状态槽指向共享来源或当前私有 folio。每 CPU 提示和单页快路径复用查找结果；跨页操作最多以 64 页为一批。

私有热读通过 cache gate 和范围锁保护页内容，再执行 nofault 用户复制。目标用户页缺页或存在别名时，通用路径先取稳定快照，再到锁外复制。共享读取直接使用来源地址；连续缺页可以批量安装只读 PTE。

准备操作提前取得池页引用，并建立描述符、文件登记候选和 DAX 索引位置。准备后的读取仍引用共享来源。首次写初始化目标页，发布私有状态，激活匹配登记，再更新文件缓存索引及已有 PTE。对齐的 4 KiB 整页覆盖直接填入用户数据；部分写先保留旧字节，跨页和缺页输入经锁外暂存。

| 状态 | 正文与所有权 |
| --- | --- |
| 共享 | 读取不可变来源 |
| 已准备 | 描述符持有目标池页引用，读取继续使用共享来源 |
| 正在填充 | upper 锁保护初始化 |
| 私有 | 原引用转交活动私有页，加入修改与脏页集合 |

`IDAX_PREPARE_POOL` 和 `IDAX_CANCEL_POOL` 以 4 KiB 对齐范围操作，每次最多 16 MiB。取消清理未消费描述符；池 backing 的物理驻留由宿主文件生命周期决定。

无 VMA 的普通写已经跳过 mmap 登记及 DAX 索引转换。存在映射时，连续写最多 64 页共用 VMA 遍历，按地址范围合并 TLB 刷新。已形成的 `MAP_PRIVATE` 匿名副本保持独立；原文件别名指向当前私有内容。

## 缓存索引、映射和生命周期

当前私有 folio 由 `idax_upper` 持有。`mapping->i_pages` 中的 IDAX 私有 DAX 条目借用这一所有权；`handoff` 登记维护文件页与私有页的关系。

转换先初始化正文，再发布 private 指针并原位替换 DAX 条目，最后更新已有 PTE。更新保留当前映射权限，完成 TLB 刷新后释放旧引用。文件布局变化、truncate、打洞、回收和封存都清理匹配旧页的索引与登记。

| 资源 | 持有者与释放条件 |
| --- | --- |
| 准备对象 | 描述符持有一个页引用，消费时转交，取消时释放 |
| 活动私有页 | upper 持有一个所有者引用 |
| 文件 PTE、临时访问、外部固定页 | 各自持有原生页引用 |
| DAX 私有条目、文件登记 | 借用 upper 引用，在所有者释放前移除 |
| 池绑定 | 所有引用释放后解绑；来源设备描述随设备生命周期存在 |

锁顺序为文件布局失效锁、缺页门闩、登记锁、upper 锁、DAX XArray 锁。页表更新在状态提交结束后取得 VMA 索引锁和 PTE 锁。回收先以缺页门闩排空提交，再清理索引和登记。当前 ext4 PMD 入口回退到 4 KiB 页路径。

## 写回和文件同步

upper 维护脏页和修改序号。后台按积压与设备速率选择 256～8192 页预算，普通状态限制为 64 MiB/s；积压达到容量的 50% 时按设备速率排空，降到 25% 后恢复限速。fsync、压力写回和 checkpoint 主动推进。

写回先保护可写映射，以最多 64 页一批生成稳定快照，默认最多 4096 页 BIO 在途，即 16 MiB。完成时核对修改序号，写回期间再次修改的页保留脏状态。

NBD 和 ublk 共用 `OverlayUpper`。后端共享容量为 64 的任务队列，单次最多处理 16 MiB；当前默认 ublk 注册缓冲为 4 MiB。首次修改分配持久槽，重复写复用槽位。数据写回后，池正文与 upper 文件缓存同时存在。

文件同步顺序为：私有范围写回、ext4/JBD2 日志提交、最终设备 fence。PREFLUSH 和 FUA 推进相应持久化屏障。宿主排空写出队列，同步 OverlayBD 数据与索引，再持久化 IDAX 的 `state.json`、layout delta 或 `fence.json`。这些恢复记录使用临时文件、文件同步、rename 和目录同步。

## 存储索引和来源

OverlayBD native index 保存逻辑块到 upper 文件位置的映射。当前 IDAX 另有一套持久 radix 视图：每个 256 KiB chunk 覆盖 64 页，变化路径写入新节点，未变化子树继续共享。

每代维护成员位图、物理范围和布局版本；数据写入序号与持久序号单独推进。常驻发布器预写候选根，staging 通过文件事件接收成员增量，向 guest 登记下一次切换所需的来源。初始 manifest 已改为紧凑来源表示，初始 table 和 checkpoint base 复用同一文件。

ViewHandle 的租约树维持来源存活。视图、导出、运行实例、准备任务和活跃绑定各自持有来源引用。本地完整页可以直接绑定；压缩、远程或跨来源页先生成完整共享页，再完成来源登记和 READY。

## checkpoint 与恢复

池 P 封存后作为只读来源；新修改进入池 Q。父实例保留原挂载、文件描述符、应用 PTE 和 KVM 页身份，消费者通过发布视图打开相同来源。

| 模式 | 恢复应用前完成 | 恢复应用后完成 |
| --- | --- | --- |
| durable | 冻结、写回、设备同步、封层、持久根发布、切换 Q | 退休对象清理 |
| memory | 冻结、收齐状态、保护 P、发布内存根、切换 Q | 保存 P、持久根发布和 durable ACK |

运行期提前创建 Q、登记变化成员并准备候选根。冻结时排空应用写入与缺页，完成 ext4 元数据及日志，取消未消费准备对象，补齐来源登记。DETACH 关闭旧 upper 写入口并清理借用索引，KVM 封存接口把池别名变为只读，随后发布来源、安装 Q 并恢复应用。

memory 保存持有 P 的独立命名链接。已完成写回且未再次修改的正文直接复用，其余按连续范围写出；随后封层、发布持久根并保存 durable ACK。Q 的 FUA/FLUSH 等待 P 的持久化完成。当前协议在上一代 durable ACK 完成后开始下一次内存切分。

DETACH 前可以取消准备；之后按已记录事务阶段继续发布。服务重启读取活动代和保存任务，完成中断的轮换。持久确认后的 sealed payload 缓存会执行定向释放，存活消费者继续引用封存池。

## 源码入口

| 模块 | 内容 |
| --- | --- |
| [linux/idax/upper.c](../linux/idax/upper.c)、[pool.c](../linux/idax/pool.c) | 私有页、准备、缓存、写回和池引用 |
| [linux/idax/handoff.c](../linux/idax/handoff.c)、[checkpoint.c](../linux/idax/checkpoint.c) | 文件映射登记和切换 |
| [linux/patches](../linux/patches/) | ext4/DAX 接口、同步、页表替换和冻结 |
| [src/overlay_upper.rs](../src/overlay_upper.rs) | 稳定槽、写出队列、同步及恢复 |
| [src/prepared.rs](../src/prepared.rs)、[view.rs](../src/view.rs)、[index_store.rs](../src/index_store.rs) | 持久候选树和视图 |
| [linux/qemu](../linux/qemu/)、[linux/host-kvm](../linux/host-kvm/) | 来源绑定、staging、池封存及 KVM 支持 |
| [src/bin/support/memory_save.rs](../src/bin/support/memory_save.rs) | memory checkpoint 后台保存 |

各项成本与实测结果见[内存与 IO 分解](MEMORY-IO-ANALYSIS.md)。
