# 阶段 0 · ext4 分配后到正文提交前的窗口

**当前 W 路径没有把首次延迟分配产生的未初始化块直接交给 D 的安全接口。** 分配返回到加入 bio 之间确有代码区间，但 ext4 在此期间仍负责该页的写回和后续 extent 转换。新文件若先自然写回，再改写同一已初始化块，可以另算后一个版本的机会。仅在冻结后查到盘块不足以证明此前有机会。

## 核查范围

行号取自 [Linux 6.19.9 锁定版本](../../../IDAX_sandbox/config/sources.lock.json) 经 [guest 构建](../../../evaluation/setup/build.py) 和 [交接补丁](../../../idaxfs/linux/patches/linux-handoff.patch) 处理后的 `IDAX_sandbox/build/opt19-next/vendor/linux/`。以下只讨论 4 KiB 块和页、无日志、启用 `delalloc` 与 `dioread_nolock` 的普通 extent 文件。三个切点标记都应读到块长 4096 和标志值 3。该值描述挂载状态，具体页还须看映射和写回事件。

本次核对的安装目录 `integrated/kernel/vmlinux` 与探针构建目录 `kernel/vmlinux` 的 SHA-256 分别以 `eeb2938038c7` 和 `088ae89f53fb` 开头，二者有差异。下文说明源码约束，运行证据以实际安装和回执为准。

## 停写、分配和完成的先后关系

1. `fs/super.c:2044–2061,2110–2145` 的 `do_freeze_super` 依次等普通写者和写缺页退出，调用 [idax_handoff_presync](../../../idaxfs/linux/idax/native_handoff.inc#L465)，再调用 `sync_filesystem`，之后才进入 `SB_FREEZE_FS`。后台写回仍可与扫描并行。`fs/sync.c:54–70` 在同步中发起并等待写回。`fs/ext4/super.c:6446–6457` 的 `ext4_memory_freeze` 对无日志盘返回 `-EOPNOTSUPP`。[broker](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L343-L443) 在冻结、封层后才调用主动交接。
2. `fs/ext4/inode.c:1989–1995,2010–2055` 的 `ext4_da_map_blocks` 和 `ext4_da_get_block_prep` 可以给延迟分配的 buffer 设置 `Mapped` 和占位块号。`Delay` 页仍无可用盘块。`ext4_alloc_da_blocks`（3302–3341）直接调用 `filemap_flush`，会启动数据写回，不能用它制造只分配的样本。
3. `fs/ext4/ext4_jbd2.h:416–430` 和 `fs/ext4/inode.c:2375–2394,2477–2527` 中，满足条件时 `mpage_map_one_extent` 以 `IO_CREATE_EXT` 请求映射。新分配的 extent 标记为 `UNWRITTEN`（`fs/ext4/extents.c:4436–4447,4477–4501`），`io_end` 接下转换责任。`mpage_process_folio` 会先清 buffer 的 `Unwritten` 位。对已锁定且映射完整的页，`mpage_map_and_submit_buffers` 紧接着调用 `mpage_submit_folio`，随后才解锁（`inode.c:2270–2275,2320–2338,2065–2093`）。仅凭此时 buffer 位已清不能确认 extent 已初始化。
4. `fs/ext4/page-io.c:439–463` 在 `bio_add_folio` 成功后才为无需转换的整页调用 W 的 `idax_handoff_submit`。`ext4_io_submit` 发出 bio（400–410）。`ext4_end_bio` 记录错误，`ext4_end_io_end` 只在写回未失败时尝试转换（352–398、178–214）。缺少正文或提前宣告成功，可能使文件读仍见零值，或使块读暴露旧内容。

## 探针能支持的判断

- [记录器](../../../evaluation/checkpoint/probes/probe.c) 的 `w` 在 [write_end](../../../idaxfs/linux/idax/native_cache.c#L977) 入口取身份，正返回时追加。ext4 可以先解锁再返回（`inode.c:3251–3260`）。跨 CPU 顺序无法唯一归属时只能列为未知。`S…E` 包围 [逐页扫描](../../../evaluation/checkpoint/probes/ownership.h)，`C` 是该页当时的状态，`I` 用于复核 inode。排他位仅反映 guest 当时的引用和映射检查。扫描不固定页，无法证明宿主撤写。`Z` 在冻结成功返回时追加，但时间戳取自函数入口，完成边界用记录序号。
- [映射和块事件](../../../evaluation/checkpoint/probes/writeback.h) 中，`M` 只覆盖成功且带 `CREATE` 的 extent 路径，三个位分别为 `NEW`、`UNWRITTEN`、`IO_SUBMIT`。`NEW` 也可能来自拆分已有未初始化 extent（`extents.c:3956–3975,4029–4034`）。同块成功写完后的 `M=4` 支持已初始化的判断，探针没有独立记录 `CONVERT`。缺少 `M` 不能推断从未分配。
- `b` 记录进入 `ext4_bio_write_folio`，早于加入 bio。其转换位属于整个 `io_end`。须按同一修改版本匹配盘块的全部八个扇区，核对请求发出 `Q`、重新排队 `J`、完成及错误 `K`。这些记录只覆盖 guest 工作盘的写请求，不证明宿主持久化或跨进程同页。

**退出条件**　若只观察到延迟分配、未初始化、已提交或无法排他的页，保留各项上限，停止扩大免写回实验。按[原页交接计划](../OWNERSHIP.md)仍可独立验证允许正常写回时的单页持有。重启免写回路线需要可复核的稳定脏页，或由 ext4 协调分配、转换、失败回滚和同代文件及块读的接口。继续保留原冻结和同步语义。
