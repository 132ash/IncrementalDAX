# 从 guest 写请求到宿主上层索引

**本版有两个可定位的限制。** Firecracker 每个普通写请求只收一个数据段。宿主 Hybrid 上层对同一可写层的写操作持独占索引锁，等待正文 I/O 时也持锁。现有诊断能量出 guest 的请求长度、重排、在途时间和冻结窗口内的 native 写字节，无法单独量出索引锁等待了多少毫秒。

以下核对 IDAX 组可写工作盘 `/dev/vdb`。源码版本见[依赖锁定文件](../../../IDAX_sandbox/config/sources.lock.json#L4-L20)。下文的 AgentENV、Linux、Firecracker 行号分别对应本地应用补丁后的 AgentENV `0d9027e`、Linux 6.19.9、Firecracker `90288c3` 源码。定位 OverlayBD 时以 AgentENV 的 `storage/overlaybd/src/` 为根，见[存储集成脚本](../../../IDAX_sandbox/scripts/apply-storage.py#L1-L17)和[上层直接 I/O 补丁](../../../idaxfs/dependencies/agentenv.patch#L388-L400)。

## 请求在哪里拆分

| 层次 | 本版路径和限制 |
| --- | --- |
| guest 块层 | Linux `drivers/block/virtio_blk.c` 第 1256–1284 行在设备没有声明 `VIRTIO_BLK_F_SEG_MAX` 时取 `max_segments=1`。见 `block/blk-merge.c` 第 337–367、537–551 行。应用连续偏移和 ext4 连续盘块仍可能对应多个 guest 物理段，须拆开传输。一个段也可以跨多页。 |
| virtio 与 Firecracker | 在 `src/vmm/src/devices/virtio/block/virtio/` 下，`device.rs` 第 319–331 行没有声明多队列、间接描述符或 SEG_MAX，`mod.rs` 第 25–31 行和 `../queue.rs` 第 19 行给出单队列 256 描述符和 128 项 io_uring。按 `request.rs` 第 244–308、366–389 行，每个普通读写占头、数据、状态三个描述符。环里同时仅放普通读写时最多容纳 85 条。 |
| VMM 到 ublk | AgentENV `src/sandbox/firecracker/sandbox.rs` 第 2179–2191 行选择 direct 和 Async，另[协商写回与 FLUSH](../../../IDAX_sandbox/scripts/apply-agentenv.py#L66-L71)。Firecracker `io/async_io.rs` 第 246–325 行为每条写提交一个写操作，地址不满足对齐时使用中转缓冲，flush 提交 fsync。宿主块层还可以合并或拆分请求。 |
| native 设备 | [broker 默认一队列](../../../IDAX_sandbox/src/agentenv/broker.rs#L282-L296)。[每队列深度为 16 除以队列数](../../../idaxfs/src/bin/support/native.rs#L349-L373)，[单请求上限 256 KiB](../../../idaxfs/src/bin/support/native.rs#L181-L204)。若 guest 一次成功写超过 256 KiB，单个 ublk 请求无法承载。更小的写也无法仅凭长度断定与 ublk 一一对应。 |

**如何读重排和深度。** Linux `drivers/block/virtio_blk.c` 第 416–421、473–521 行先批量调用 `blk_mq_start_request` 触发 issue，再尝试入环。入环失败能触发 requeue。因此 [guest 探针](../../../evaluation/setup/next_io.c#L300-L393)的峰深可以超过 85。这个峰值包含已尝试派发、尚未入环的请求。它不能用来推算有多少请求同时在宿主写正文。

- `issued`、`bytes`、原长度分桶和 `wait_ns` 按派发尝试累计，包含重排。等待从可用的请求记账起点算到该次派发，可能包含批处理、屏障和上次尝试。
- `successful`、`completed_bytes`、`completed_*` 长度分桶只计成功的最终完成，按本次派发所在阶段归属。长度按整条请求统计。阶段起止有跨界请求时，和 native 计数窗口可能有偏差。
- `service_ns` 从派发到最终完成，合计可因并发超过墙钟。`write_busy_ns` 是阶段内有在途写尝试的时间并集，`write_depth_ns` 是在途量的时间积分。两者均涵盖尚未成功入环的时间。成功请求与派发尝试的字节差不能算作设备重复写入。

## Ruff 的物理块归属

仅 Ruff 诊断启用[按成功完成位置记账](../../../evaluation/setup/next_io.c#L224-L272)。以 `/dev/vdb` 的 8 个连续对齐扇区为一块。每块 1 B，每代用独立的两位，最多 4 代，内存上限 32 MiB，覆盖前 128 GiB 盘空间。记录实际完成时刻，区别于上表按派发阶段归属的请求。上一代 thaw 返回后重新计数。冻结完成至 thaw 返回的写另列 `after_cut_bytes`。

- `full_pages` 为完整块写次数，等于唯一块数 `unique_blocks`、同代重复写次数 `repeat_writes` 和超范围的 `untracked_pages` 之和。首尾不足整块的字节单列 `unaligned_bytes`。指的是完整块传输，不能据此认定应用覆盖了整页。
- `before_then_freeze_blocks` 仅计冻结入口前完成过写入，且在冻结期间又完成写入的唯一块。后者每次完成各计入 `before_then_freeze_writes`。两项都覆盖整盘，含文件系统元数据，同块可能已被回收重新分配。
- [样本关联](../../../evaluation/checkpoint/io_probe.py#L74-L113)按本代 guest 扇区查询，分别给出 `before`、`freeze`、`both`、`unknown`。缺少扇区、范围外以及该代没有观察到整块成功写入时均为未知。只凭块号没有 inode 或内容版本保证，仍需结合封层来源和正文校验。

## 上层锁在哪一段

[组合启动器](../../../IDAX_sandbox/scripts/native_runtime.py#L24-L43)选择 HybridLogStructured 和 ioEngine 2，复用 [native 目标](../../../idaxfs/src/bin/support/native.rs#L51-L58)。以下三层锁作用不同。

1. [native 请求屏障](../../../idaxfs/src/bin/support/native.rs#L139-L170)允许普通读写共享。FLUSH 和带 FUA 的写独占屏障并等待同步。OverlayBD `lsmt/file/readwrite.rs` 第 1354–1366 行先处理待提交映射，再同步正文，索引写入代次变动时还同步索引。
2. `image/image_file.rs` 第 899–916 行在写入时共享图像状态锁。[冻结后封层](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L340-L376)另走 [checkpoint](../../../idaxfs/src/bin/support/native.rs#L422-L428) 独占屏障，`image/native_snapshot.rs` 第 158–188 行独占图像状态、封旧层并构造新根。
3. `lsmt/file/readwrite.rs` 第 762–856 行在每个分块开始取得 `ComboIndex` 写锁。默认分块上限 4 MiB 大于 ublk 上限。第 629–697 行再按可写层已有映射拆成片段。普通非零映射原地覆盖，空隙和 ZERO 映射追加正文，并为每段追加一条 16 B 映射。新映射在本块写完后插入内存索引，随后释放锁。因此不同逻辑范围的写也会在同一层串行。第 1188–1204 行读取可写层正文时跨 I/O 持读锁以避免撕裂，只读下层时可提前释放。

正文通过 `backend/local.rs` 第 454–478 行 direct io_uring 写入。索引走 `image/image_file.rs` 第 644–654 行普通读写文件，默认映射组提交大小为 0，见 `lsmt/file/readwrite.rs` 第 209–212、603–624 行。小映射追加走 `backend/local.rs` 第 561–582 行同步调用的缓冲写 `write_all_at`，返回时不保证持久化。单次上层请求可以涉及多段正文和多条索引，也可能原地覆盖而没有新增索引。

## 现有证据能否归因

[native 计数器](../../../idaxfs/src/bin/support/native.rs#L29-L48)的 `barrier_ns` 记录最外层请求屏障的获取时间。[write_ns](../../../idaxfs/src/bin/support/native.rs#L118-L128)覆盖图像写调用，包括内部等待、映射规划、正文和索引。两者均无 `ComboIndex` 等锁与持锁的单独计时。即使拿到两个累计值，也无法相减得到索引锁等待。

[保存回执](../../../evaluation/workloads/runner/vm/dax_evidence.py#L105-L115)从冻结前后 native 计数中保留写字节，[离线导出](../../../evaluation/checkpoint/io_probe.py#L231-L244)把差值、封层前整个上层正文及索引长度、封层构建块索引的字节分别列出。文件长度扣除各自 4 KiB 头，按每条 16 B 换算上层索引条数。该条数没有请求时间与范围，也不能替代物理设备 I/O 计数。

若下一步要区分锁竞争和正文时延，可仅在单独诊断构建中按同一请求记录索引锁申请、取得、释放以及各片段正文和索引完成时刻，并与冻结起止对齐。需同时核对有等待者的时间并集和关键请求完成次序，避免把多个请求同时等待同一持锁者的时间相加。
