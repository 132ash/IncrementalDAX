# A10：挂载后的私有写入与文件操作

本说明记录 A10 提交时的边界。当前分支已由 [A11](../A11/README.md) 实现带 upper 的 mmap，
由 [A12](../A12/README.md) 实现封层交接；下文“尚未实现”是该历史步骤的状态。

本步按 [DAX 实现计划](../../../docs/agentenv-incremental-dax/design/05-dax-implementation-plan.md)
5.1.5 和 [A10 验收范围](../../../docs/agentenv-incremental-dax/design/03-implementation-plan.md#a10-挂载后的写入和文件操作)
实现普通文件 I/O。**同一挂载、inode 和 fd 中，未修改页保持共享 DAX，修改页进入实例独立的 upper。**
目录、位图、inode 和 journal 的写 BIO 使用同一私有逻辑页索引。

实际结果见 [RESULTS.md](RESULTS.md)。本目录集中保存步骤说明、测试脚本和验证记录；
可复用实现留在 `linux/idax/`，上游内核的修改保存为受版本管理的补丁。

## 1. 从 A9 到 A10 改变了什么

以 `payload` 的 8 个已分层数据页为例：

```text
read：文件偏移 → ext4 extent → 逻辑页 → 共享层的 DAX 地址
write(p1 的 31B)：读取旧 p1 的 4KiB → 暂存页合入修改 → 写 upper 的完整 4KiB
                 → 发布 p1 的私有 folio 和 upper offset
再次 read：p0、p2…p7 继续 DAX；p1 从这一份私有 folio 复制给应用
另一挂载：仍读原来的 p1；共享层文件和绑定未改动
```

没有按 inode 翻转 `S_DAX`，没有把普通 folio 插入 inode 的 DAX XArray，也没有合并
共享层为每实例的 ext4 镜像。测试中的完整 `reference.ext4` 仅用于普通块设备对照。

**mmap 属于 A11。** 只要视图带 upper，本步对所有文件 mmap 返回 `EOPNOTSUPP`，包括
只读 mmap、MAP_PRIVATE 和临时只读挂载。这避免只读 PTE 在后续 write/remount 后仍指向旧页。
未接 upper 的 A9 只读视图仍支持原有 mmap；测试让该映射贯穿另一实例的修改、截断和删除。
没有把这个边界称为已经完成 mmap 失效或完整 POSIX 支持。

## 2. 模块职责与调用顺序

| 位置 | 负责什么 | 不依赖什么 |
| --- | --- | --- |
| [upper.c](../../linux/idax/upper.c)、[upper.h](../../linux/idax/upper.h) | 私有逻辑页索引、folio 所有权、完整页 COW、独立块后端写入和 flush | ext4、PCI、宿主路径、层格式 |
| [idax.c](../../linux/idax/idax.c) | 连接共享范围与 upper；处理逻辑设备 BIO、DAX 回调和控制 ioctl | ext4 的 inode/目录结构 |
| [0004 补丁](../../linux/patches/0004-idax-private-block-cow.patch) | DAX 页级读写/清零分流；ext4 不支持路径的准入控制 | upper 的槽位分配和存储格式 |
| [uapi.h](../../linux/idax/uapi.h) | 在视图使用前接入 upper；查询页状态和成本 | Rust 内部对象布局 |
| QEMU | 沿用 A9 共享只读设备；标准 virtio-blk 承接每实例 upper | 文件系统语义 |

`IDAX_ATTACH_UPPER` 接收 guest 已打开的块设备 fd，而非宿主路径。在任何 view opener
出现前才能调用；重复 attach、活跃挂载中 attach、只读 fd、同一个 upper 被两视图占用、
直接以 idax 逻辑设备充当 upper 均拒绝。宿主控制器负责提供**新建、专属**的 upper 文件。
后端打开/关闭在控制锁外执行，配置中的标记阻止并发打开、查询和销毁，避免与块设备
`open_mutex` 的锁顺序相反。该接口是受 `CAP_SYS_ADMIN` 保护的实验控制面，不接受不可信的块设备拓扑。

ext4 继续处理 extent 分配、文件大小、orphan 和 journal。原有 `i_rwsem` 串行化普通
写入、truncate、hole punch，并与 read 的共享锁配合。DAX 页级回调优先查询 upper：
已有私有页就读取它；未私有化的读取返回 `-ENODATA`，由原 `dax_direct_access` 路径完成；
所有写入必须进入 upper。对已私有化页，`direct_access` 明确拒绝返回旧共享 PFN。
不适合 DAX 的文件在带 upper 的视图中打开时拒绝，避免悄悄走普通数据 page cache。

upper 用自己的 XArray 保存 `逻辑页 → {folio, upper_offset}`。每个视图一把 mutex
保护页更新和 flush；首次部分写补齐旧页，完整覆盖跳过读取旧数据。用户缓冲区先在
upper 锁外复制到短期缓冲区，锁内补齐暂存 folio，完整页后端写成功后才发布新状态。
重复写保留原 canonical folio；EFAULT 不改变已发布内容，短写只更新成功复制的前缀。
私有页读取也先在锁内取得字节快照，再在锁外复制给用户。这样用户缺页不会持着 upper
锁去获取 `mmap_lock` / 文件失效锁，与 truncate 的锁顺序形成环路。
共享读取不分配这个短期缓冲区。

元数据 BIO 在每视图的有序工作队列中处理，再提交 upper BIO。这样不会在
`submit_bio` 的递归提交上下文内等待子 BIO，避免堆叠块设备死锁。READ 和 WRITE 查询
同一个私有索引；PREFLUSH/FUA 对应的 flush 传到 virtio-blk 后端。写入是同步完整页写回，
本步的 canonical folio 不保留待异步回写的脏状态。`fsync`/journal barrier 才承诺
后端持久化，普通 write 完成不能替代它。

底层 I/O 或 flush 失败后 upper 保持错误状态，后续访问返回错误；不能退回 lower
而读到旧版本。容量不足在发布新私有页前返回 `ENOSPC`，已有页继续有效。

## 3. upper 布局、持久性与资源边界

布局沿用 [A5](../A5/README.md) 的核心约束：每实例独立文件、4KiB 完整页、稠密正文
槽位、逻辑页索引与正文位置分离。Rust 不能直接作为内核函数调用；此处实现同样的 COW
语义，并通过标准 virtio-blk 写入独立宿主文件。**不是直接复用 Rust `WritableLayer`
的运行时对象，也未声称 A12 的 catalog/checkpoint 已接入。**

```text
upper-a.data：slot 0 | slot 1 | slot 2 | …
每槽 4096B；首次写分配下一槽；同一逻辑页后续写覆盖原槽
guest 索引：logical_page → slot * 4096
```

virtio-blk 要求启动时已知容量，因此测试给每个 upper 建立 32MiB 的**稀疏容量文件**；
不预分配正文，实际占用随写入增长。`st_size` 是上限，`st_blocks * 512` 才是分配空间。
这与 Rust 动态增长的文件长度有差别，文档和结果分开记录。后续封层可按有效槽位导出
同一个文件的对齐范围；本步不实现封层，也不改动既有 DAX 绑定。

私有槽位数不超过 `min(upper 容量, view 长度) / 4096`。每个有效私有槽持有一个 folio，
直至 view 销毁；truncate 后的空闲逻辑块暂不回收槽位，重新分配该块时由 ext4 正确清零。
没有声称实现了私有 folio 的内存压力回收。文件数据 folio 数与所有私有页数不是同一指标：
后者还包含 ext4 元数据和 journal 页。

与 A5 未封层 upper 相同，**索引只在当前 view 生命周期内有效**。`fsync` 保证正文落盘，
卸载再挂载同一个 view 能使用其索引；view 销毁、guest/QEMU 重启后不能直接重新 attach
旧 upper 当成恢复。A12 将负责持久索引、封层与恢复。此处没有增加临时磁盘格式或内容摘要。

## 4. 复现

复用已有 A9 内核源码、QEMU、guest-root 和 Rust 工具链；不重建根盘，不修改宿主内核。

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
# 增量构建，并各跑一次普通、KASAN/lockdep、常规 KCSAN
bash steps/A10/test.sh

# 开发时只跑一套，仍包含全部 A10 断言
bash steps/A10/test.sh basic

# 已构建时，直接运行并自选记录目录
python3 steps/A10/run.py --profile basic --validation-dir steps/A10/validation/manual
# 等价的统一入口
python3 linux/env/run-guest.py --suite a10 --profile basic
```

`test.sh` 默认按 basic、kasan、kcsan 顺序运行，支持传入一个或多个 profile。
串口、KVM 记录和 JSON 摘要集中在 `validation/`；完整现场在忽略目录
`runtime/runs/a10-*/`。重新验证会覆盖同名 profile 的结果，保留独立轮次时用
`--validation-dir`。任何断言、内核 WARNING、BUG、KASAN/KCSAN、Oops 或锁诊断都判失败。

每轮只启动一台 1GiB/4 vCPU KVM guest，挂载两个独立 upper 的视图、一个 A9 只读视图
和一个普通 ext4 参考盘。数据集为 32MiB 稀疏 ext4，复用 A9 的初始层、封层、压缩准备页、
组合页和零页，因此从第一次读取开始就不是单一 backing。没有全局 drop_caches、
长时间压力循环或新的校验和步骤。

## 5. 每项测试回答什么

| 检查 | 实现与通过条件 |
| --- | --- |
| 单页 COW | 8 页文件只写第 2 页的 31B；查询得到恰好 1 个私有数据页，旧页读取增量为 4096B，inode/fd 不变 |
| DAX 与缓存 | ftrace 出现 `dax_iomap_rw`；驱动 DAX 调用增加；普通文件 XArray 中普通数据 folio 为 0；私有页查询不再报告旧 DAX PFN |
| 实际写回 | 第一次 fsync 后宿主直接读取 upper 对应槽位比较字节；结束时逐一比较所有私有逻辑页与 upper 原始块读取 |
| 用户复制失败 | 全失败不改变原私有/共享数据；扩展写失败保持文件大小；两段 iovec 的后一段不可读时，短写前缀正确且其余字节保留 |
| 普通文件语义 | 部分/跨页写、追加、稀疏创建、缩短再扩展、部分和整页打洞；rename/hardlink/unlink 后 fd 仍正确 |
| 元数据 | mkdir、chmod、xattr、硬链接与覆盖 rename；同样操作在普通 ext4 上执行，递归比较文件字节、权限、链接数和目录树 |
| 小范围随机序列 | 固定种子、64 次 write/truncate/punch，每次与 bytearray 模型比较；在 idax 和参考盘各跑一次 |
| 实例隔离 | 两个子进程分别修改两个挂载的同一路径，各 24 次；字节与创建的目录互不影响；只读第三实例的旧映射始终不变 |
| 文件系统一致性 | 卸载后 `e2fsck -fn /dev/idaxN`；同一个 view 重挂后的树相同；这是正常卸载验证，不是断电/重启恢复 |
| 容量与 I/O 错误 | 仅一页容量的 upper 拒绝第二页且保留第一页；dm-error 注入真实块写错误，后续读取报 EIO，不退回 lower |
| 生命周期与准入 | 挂载后/重复/共享 upper 的 attach 被拒绝；带 upper 的 mmap 被拒绝；使用结束后 destroy 释放页和 backing 引用 |
| lower 未被修改 | 宿主在整轮前后逐字节比较全部共享对象；没有用哈希替代比较 |

此外对 A1–A9 Rust、A9 实际只读共享路径和普通 ext4 环境各做一次回归，具体命令与记录
见结果文件。资源耗尽、错误注入仅作用于本轮的一次性测试盘。

接口依据是项目使用的 Linux 6.19.9 源码及内核官方
[DAX 文档](https://docs.kernel.org/filesystems/dax.html)、
[块设备 flush/FUA 文档](https://docs.kernel.org/block/writeback_cache_control.html)。
本项目新增回调是实验接口，不是上游 Linux 已有的任意混合页能力。
