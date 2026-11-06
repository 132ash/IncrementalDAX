# checkpoint 与恢复

本文说明 durable 流程。第 17 轮新增的 memory 模式在一致内存版本发布后恢复应用，再由独立任务保存；双确认、日志边界和同步依赖见[内存切分](../../performance/17-inplace-dax-seal/docs/details/MEMORY.md)。

checkpoint 将当前 upper 封存为不可变来源，持久化新视图，再让父实例接入下一代 upper。应用恢复时，快照已经可以独立打开，原 fd、挂载和 VMA 继续使用。

upper 是实例的当前可写层，包含缓存和写回目标；epoch 是两次 checkpoint 之间的一代写入；chunk 是连续 64 个 4 KiB 页组成的索引块。候选根保存本代准备发布的视图，发布后成为可独立打开的快照入口。

## 运行期准备与暂停内发布

| 时段 | 接口与工作 |
| --- | --- |
| 运行期 | `layout_changes` 消费新增成员，worker 预写 chunk 索引和候选根；QEMU 准备来源映射，guest STAGE 核对并登记成员，宿主收到确认后推进游标 |
| PREPARE_RANGES | 排空写入者，冻结 ext4，补写脏页；原 RAM 路径撤销映射，池路径对原页写保护，随后同步 TLB |
| 收敛 | 消费最后的布局增量，STAGE 补齐尾部，持久化事务意图 |
| DETACH | 关闭 guest 的旧 upper 写入口 |
| SEAL / PUBLISH | 后端关闭来源写描述符，核对身份、布局版本和数据 fence，原 inode 封层，激活只读来源，持久化根与发布记录 |
| ACTIVATE / FINISH | 切换候选 chunk 根和 upper，解冻，排队回收旧 epoch |
| 解冻后 | 新共享读缺页一次最多建立 64 页映射，池路径的既有映射继续有效；首次写执行 COW，更新宿主运行时表并回收旧缓存 |

首次覆盖逻辑页时分配稳定物理槽。256 KiB chunk 保存精确的 64 位成员集合与物理子区间；重复覆盖只更新数据进度。`layout_revision` 表示布局进度，`write_sequence` / `durable_sequence` 表示数据写入与持久化进度。普通全零写和设备 discard 在稳定槽内写零。

宿主 staging 默认每 50 ms 消费一次增量，原 RAM 路径的层文件缓存预热预算为 8 MiB。池路径将正文预热预算设为零，保留索引和范围准备，并在解冻后释放正文写回缓存。布局游标包含 upper 身份、服务 session 和版本；服务重启或 epoch 变化时重新注册。下一 upper、候选索引和租约在应用运行期间准备。首次读取旧页级索引时转换为 chunk 索引，后续 checkpoint 复用已转换的根。

池路径在持久发布前保护宿主区间，ACTIVATE 核验只读状态并交接同一设备页。详细顺序和恢复边界见[第 17 轮实现](../../performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md)。

后台轮询负责布局目录压缩，将累积增量合并为完整目录。同步 STAGE 请求只消费布局增量，保持准备路径的工作量集中在新增成员上。

显式“准备完成”模式在应用停止写入并完成 fsync 后，先结束后台轮询、等待在途维护完成，再登记范围并进入 PREPARE。在线模式在应用写入期间持续登记；最终冻结后再补齐尾部。

运行期交接分为三步：

1. 宿主读取同一布局版本的新增成员，准备 QEMU 来源映射，将范围增量发给 guest。
2. guest 完成 STAGE 登记，返回 `STAGED` ACK，携带代次、布局版本和累计页数。ACK 是确认消息。
3. 宿主核对三项值后推进 guest 确认游标。持续负载控制循环每秒发起一次登记，应用写入同时继续；开始 checkpoint 前等待在途登记完成。

暂停内从确认游标补齐最后的新增成员。STAGE 对逻辑成员、物理地址和绑定代次逐范围核验，并对重复成员去重。绑定是一段 DAX 地址窗口与层文件区间的对应关系；同一绑定代次内的元数据稳定，因此一次 STAGE 只读取一次该绑定的起点、长度、文件偏移、代次和层编号，后续范围复用这些值检查边界。每个修改 chunk 分配一个描述，每个绑定持有一个引用。ACTIVATE 核对最终布局版本与登记页数，再切换根。

## 候选来源与持久索引

catalog 是保存层编号与文件身份的目录。它为活动 upper 预留 layer ID，并通过租约保留其 inode。候选根引用该 ID，普通视图在来源封存后打开。QEMU `x-idax-prepare-ranges` 在 aperture 外准备只读映射，READY 保持关闭；aperture 是 guest 可见的 DAX 地址窗口，READY 表示来源已可访问。`x-idax-activate` 核对来源身份、只读权限和文件边界后接入映射。`x-idax-prepare-more` 以已有绑定及其代次复用来源描述符和租约，新增范围继续核对文件结尾、对齐与窗口边界。激活回复直接返回该来源的绑定记录，`x-idax-cancel` 释放未激活范围。

worker 按新增成员更新 chunk 叶节点，复用未变化的 radix 子树。radix 树将地址拆成若干段，逐段定位数据来源。节点预写到持久索引，发布时沿用节点 ID。格式 3 使用 chunk 叶，格式 2 的页级索引可继续读取；查询深度由地址空间决定。

一个候选 epoch 持有一份内存目录、节点租约和小型根记录。每批持久增量通过日志链连接，根记录指向已完成的链头。重新消费完整布局使用新的日志名称；根切换前，旧链仍可恢复。取消候选时释放租约、未封存来源与候选日志。GC 保留尚未发布的来源，事务负责显式取消。

## 持久化与恢复

最终发布依次确认 **数据与布局目录 → 候选索引节点 → 封层标记 → 根与发布记录** 已持久化。数据 fence 记录已经完成持久化的写入序号。元数据文件采用“临时文件 → fsync → rename → fsync 目录”发布。

活动 upper 的恢复目录由 state、布局增量和数据 fence 组成。稳定覆写只推进 fence；新增成员追加布局增量。运行期轮询在增量达到当前页数（至少 256）或 64 个文件时压实目录。最终收敛和 seal 使用已经同步的目录。

compact seal 保存 epoch、device/inode、EOF、布局版本和数据序号，返回固定规模描述。恢复读取 state 及引用的布局增量，重建终态；存在 seal intent 的 upper 只向封存完成推进。状态格式为 version 3，并保留 version 1/2 读取入口。

PREPARE 到 DETACH 前可以取消并恢复写入。DETACH 后依据事务继续发布；控制器重启后读取持久阶段并核对 QEMU 实际绑定，重复提交保持相同根与代次。根发布后重启以及解冻后回收期间重启的验证见[第 14 轮结果](../../performance/14-async-checkpoint/docs/RESULTS.md)。

## 映射与退休缓存

可写映射按 inode 和文件偏移维护有序集合。原 RAM 路径在切分时合并撤销范围，完成文件映射失效与 TLB 同步；TLB 是 CPU 缓存的地址转换。池路径保留 PTE 与 PFN，只撤销写权限；使用 `--preserve-ept` 时同时保留 KVM 二级映射。MAP_PRIVATE 的匿名 COW 页保持私有。新 upper 拥有独立的页缓存和代次，pread/pwrite 与 mmap 共享当前来源。

共享读缺页使用 fault-around：从当前页向后，一次最多建立 64 页（256 KiB）的只读页表项，复用 ext4 文件范围查询和锁。页表项保存虚拟地址到物理页的转换，这一步只建立映射，数据随应用实际访问读取。批次限制在同一文件区间、VMA、PMD 页表边界及文件结尾以内；VMA 是进程的一段虚拟地址映射，PMD 是管理一组页表项的上级目录。每页独立查询来源物理页，因此物理位置可以不连续。私有设备页与空洞沿用各自的缺页路径，已有页表项及匿名 COW 页保留。写缺页、COW 和 userfaultfd 管理的缺页继续按单页处理；userfaultfd 是由用户进程接管缺页处理的接口。

该路径使用原有 DAX 页引用、反向映射和页表安装接口，在 ext4 映射失效锁及设备缺页锁的保护下执行。反向映射让内核从物理页找到引用它的进程映射。启动参数 `dax.idax_fault_around_pages` 接受 1–64，默认 64；设为 1 可在同一内核构建中比较逐页处理。边界验证见 [fault_around.c](../../tests/functional/fault_around.c)，覆盖 VMA 切分与保护、私有 COW、偏移映射和文件结尾。

旧 upper、缓存、chunk 引用和绑定引用由退休 epoch 持有。FINISH 解冻后排队回收，每个视图最多保留一代退休对象；下一次 STAGE 或 PREPARE 在冻结前等待上次回收完成。后端同样最多保留一个旧 upper 清理任务。固定 DAX aperture 为 4 GiB，绑定上限 1,024，范围数组上限 1,048,576 项。

## 协议与计时

新 UAPI 使用 STAGE（20）、ACTIVATE（21）、CANCEL_STAGE（22）、CHECKPOINT_STATS（23）和 PREPARE_RANGES（24）。STAGE 的范围记录为 48 字节：逻辑地址、aperture 地址、长度、绑定 ID、绑定代次及物理偏移。准备阶段可重放和取消；最终提交切换已准备状态。

worker 的 version 3 发布描述保存根、来源身份及统计。version 2 范围 manifest 在解冻后导出，`sources` 每个来源一项，`extents` 为 `[logical, length, source, file_offset]`。旧的二进制回执与 INSTALL 接口保留给旧交接路径；`--no-async-checkpoint` 可运行该路径。

暂停墙钟从 guest 开始切分到解冻完成。`request_to_durable_ack_ms` 计量请求到 guest 收到持久化确认，包含控制通道返回；`write_end_to_durable_ack_ms` 还包含 fsync 和准备等待。运行期 `STAGED` ACK 确认范围已登记，持久化确认发生在数据、索引和发布记录落盘之后。

持续负载同时记录在途登记收尾 `runtime_stage_drain_ms`、暂停与首次遍历，并将三项相加为 `pause_with_stage_drain_plus_first_ms`。首次遍历记录 minor fault，即无需等待磁盘读入的缺页处理次数；fault-around 可在一次处理中安装多个页表项。首次 COW、后台准备 CPU 与退休缓存分别记录。`protocol_wait_ms` 是包含宿主工作的总等待时间，宿主分项用于解释其组成。当前对照见[第 16 轮方案](../../performance/16-checkpoint-handoff/README.md)、[结果表格](../../performance/16-checkpoint-handoff/TABLES.md)和[证据索引](../../performance/16-checkpoint-handoff/evidence/README.md)。

PREPARE 保留 VFS 的文件系统冻结顺序，在此期间用 expedited RCU 加快等待已有读者退出。冻结返回后恢复普通 RCU。参数 `checkpoint.expedited_freeze=0` 用于冻结路径定位。

实现：[stage.c](../../linux/idax/stage.c)、[handoff.c](../../linux/idax/handoff.c)、[共享读缺页补丁](../../linux/patches/0019-idax-shared-fault-around.patch)、[staging.py](../../linux/qemu/staging.py)、[overlaybd.py](../../linux/qemu/overlaybd.py)、[prepared.rs](../../src/prepared.rs)。
