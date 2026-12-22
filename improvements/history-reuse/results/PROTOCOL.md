# 从首次写回到父根退出

2026-12-19 · [本轮问题](../EXPLORATION.md) · [原批回执](../../post-fork-sharing/results/writers/receipts.csv) · [复算与验收](ACCEPTANCE.md)

**在宿主收到完整写请求后、调用 Hybrid 之前，纯块方案已有比较新旧字节的入口。当前 C 没有提交历史引用的接口。** 文件提示若只在这里参与，仍须证明少查了清单或少读了旧正文。若要少传正文，必须另证宿主能独立取得并固定 guest 实际提交的字节。

## C 已经付出的成本

只取 Ruff PATR 长图 writers 的 `SNAPSHOT` 事件，派生事件也带父根信息，不能再加一次。四根均读到 `native-serve-hybrid`、`hybridLogStructured`、正文 direct I/O 和增量封层。下表为文件逻辑长度，单位 B，正文页按 4 KiB 计。

| 子根 | 封层前 data | 其中追加正文页 | 封层前 index | 封层后 data | 新写 radix 节点文件 |
| --- | ---: | ---: | ---: | ---: | ---: |
| g2r0 | 750,989,312 | 183,346 | 218,416 | 751,210,496 | 5,984,256 |
| g2r1 | 764,735,488 | 186,702 | 237,072 | 764,973,056 | 5,861,376 |
| g3r0 | 947,175,424 | 231,243 | 369,232 | 947,548,160 | 8,843,264 |
| g3r1 | 924,536,832 | 225,716 | 289,584 | 924,827,648 | 7,692,288 |

复算取 `result.json → events → dax.capture` 的 `previous_upper.{data,index}.bytes`、`sealed_bytes`、`block_index.build.written_bytes`。按封层前 data 身份定位同一新来源，四根都满足 `data.bytes − 4096 = live_bytes = source_sectors[slot] × 512`。前一式扣去数据文件头，后一式由[绑定采集](../../../evaluation/workloads/runner/vm/dax_evidence.py#L46-L55)定义，另以 [waves 的根和节点](../../post-fork-sharing/scripts/measure.py#L179-L216)重走扇区核对。无压实，`payload_copy_bytes=0`。827,007 页含元数据等非完整文件映射，见[文件分母](../archive/SEAL.md#先看同一分母)。封层增加索引、填充和尾部，不能再算一次正文复制。

- **缓存与传输。** [普通写](../../../idaxfs/linux/idax/native_cache.c#L919-L978)已经取得私有 folio。写回沿 virtio-blk、宿主 ublk 到 [Target::data](../../../idaxfs/src/bin/support/native.rs#L174-L215)。普通 WRITE 的用户缓冲已含请求正文，随后才调用 `write_at_with_ctx` 并核对返回长度。在此截住写入仍有全量传输，回执不能据此数出 CPU 拷贝次数。即便引用成功，缓存驻留、再脏和 RAM 导出仍须另测。
- **首次追加与再写。** [锁定的 AgentENV](../../../IDAX_sandbox/config/sources.lock.json#L4-L9) 集成源树 `storage/overlaybd/src/lsmt/file/readwrite.rs` 的 `plan_hybrid_write` 和 `write_internal_generic` 只按私有层索引拆段。空位或显式 ZERO 追加，已有非零映射在私有 data 中原位改写，父根同 LBA 有正文也不会触发一次下层复制。跳过一次原位写不能收回先前追加的位置。跳过第一次追加，若后来同址又要写私有正文，也可能只推迟分配。
- **计量边界。** 旧包没有逐请求 native 顺序、每次分段和 `st_blocks`，也没有四根的 `native_io` 累计值。guest 的 [Q/J/K](../../../evaluation/checkpoint/probes/writeback.h#L64-L88) 可以核算工作盘发出、重排、完成量。不能由文件长度得出宿主累计写入量、重试次数或实占变化。现工作树的 [MutationTrace](../../../idaxfs/src/bin/support/native.rs#L29-L59) 属于另一种诊断，不能补记原批。

## 一次提交在哪里生效

取 `g1r0 → g2r0` 按事件顺序首个能关联父文件摘要的完整写回样例。用 P 表示待写版本，b 表示 ext4 给它的八个扇区，H 表示该摘要在已发布父根中的一处候选正文。H 是事后标注。下图画的是**待验证的提案**，旧批走普通写，未执行任何引用。

~~~text
P 已写入 → 可选的文件提示 → ext4 确定 b，保留原 bio 和 io_end
                              ↓
            宿主收到完整 WRITE，固定版本，按父根查 H
                              ↓
         授权、代次、八扇区与字节都一致，能原子改映射？
              ├─ 否，尚未改映射 → 同一份请求走 Hybrid
              └─ 是 → 提交本分支 b → H，块读可见
                              ↓ 两路都须履行请求的同步条件
            完整成功 → 原 bio 完成 → 必要时由 ext4 转换 extent
                              ↓
            冻结排空 → 原位封层和新根 → guest 确认 → 独立快照
                              ↓
            父进程退出 → 两个后继分别恢复、覆盖、再保存

任一路短写、I/O 错误或提交状态不明 → 返回失败，禁止发布
封层、根确认或快照失败 → 不交付新快照，按已提交代次恢复
~~~

1. **候选与授权。** 提示只使用已经成功写入的范围。覆盖、截断、换页、inode 换代、分配重用和冲突的可写映射使旧提示失效。纯块路径可以独立查同一父根的任意合格 LBA。宿主从该分支获准的父根及普通文件范围解析 H，检查根代次、来源设备与 inode、封存 UUID、正文边界、偏移和长度，持有只读 FD 与[共享租约](../../../IDAX_sandbox/src/agentenv/broker_io.rs#L113-L118)。[封存头尾检查](../../../idaxfs/dependencies/agentenv.patch#L1383-L1406)和文件大小检查不足以授予新引用权。拒绝裸地址、未发布兄弟、摘要自报和用子根空闲位图作授权。
2. **版本与提交。** 最小范围限未加密、有效 4 KiB、对齐且没有缺扇区的单页。尾部、部分成功的用户写和尚不支持的请求走 C，保留原有短写可见范围。普通路径直接以受保护的请求缓冲逐字节比较 H，回退也消费同一缓冲。重叠读写、重试和分配重用必须排好顺序，提交时重验分支、b 的当前版本及来源。比较前若页可能被并发更改，先固定不可变快照或放弃提前判断。不能从已经解锁的页或用户缓冲重新取值。提前省传输还需让宿主在请求完成前持有受保护的写回版本，处理撤销与重试。现有 [b 探针](../../../evaluation/checkpoint/probes/writeback.h#L33-L62) 早于加入 bio，未提供这种保护。
3. **引用需要独立类型。** 直接将 H 的偏移塞入 Hybrid 的普通可写记录，会让后写把它当成本层原位偏移。[封层序列化会将标签清零](../../../idaxfs/dependencies/agentenv.patch#L944-L954)，[未完成封层的恢复](../../../idaxfs/dependencies/agentenv.patch#L1011-L1037)还以非零映射的最大末端确定私有 data 长度。应让引用在当前分支的索引、同步记录和重开路径都有独立表示。引用记录与私有数据、ZERO 在同一顺序中覆盖父根，先固定来源再一次发布完整映射。后写只替换命中的扇区，未改部分仍能从 H 读，混合来源页退回缓冲读。不能修改 H。若拒绝时已部分写入或无法证明未提交，禁止盲目重放，先恢复一致版本。
4. **完成与持久性。** [工作盘](../../../IDAX_sandbox/scripts/apply-agentenv.py#L66-L71)使用 Writeback。原包只有准备期 FLUSH 审计，`flush_delta=2`，同步项为 data 和 index。未证明每笔写带 FUA。[native 屏障](../../../idaxfs/src/bin/support/native.rs#L217-L282)让 FLUSH 排空先入请求并同步，对显式 FUA 先写后同步。新增引用日志、重开所需的来源保持和映射也必须受同一屏障约束，普通请求的共享锁本身不能排他更新同址映射。块成功后仍由 [ext4 的 io_end](../../page-cache-ownership/results/EXT4.md)处理未初始化 extent，任何相关 bio 失败都不能伪造转换成功。遵守原清脏、写回和错误传播顺序，转换失败也阻止发布。guest 请求完成不能证明转换完成或断电恢复。
5. **从块读到恢复。** 运行中保留普通缓存和[文件修改失效记录](../../../idaxfs/linux/idax/native_catalog.inc#L297-L341)，防止旧 DAX 路径绕过新块值。冻结后 [checkpoint 排空并封层](../../../idaxfs/src/bin/support/native.rs#L540-L555)，将每个 LBA 最新的引用、私有和 ZERO 变化合并到[新 radix 根](../../../idaxfs/dependencies/agentenv.patch#L1593-L1637)。[根确认先于主动交接](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L343-L444)。仅对已初始化且能解析完整连续只读来源的页允许 DAX，保留[可变区屏蔽](../../../idaxfs/linux/idax/native_block.inc#L76-L100)。[快照硬链接和元数据](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L465-L526)必须覆盖新增依赖。只有独立持有后才能放掉父端保护。[恢复](../../../IDAX_sandbox/src/agentenv/broker.rs#L633-L715)核对来源、绑定、冻结事务、根代次和解冻，不能靠原父进程仍开着文件。持久性边界限同机恢复。

## 为什么必须支持多重引用

固定各子根其余 C 映射，假设所有父文件摘要匹配都能按引用改写。按根独立估计，**即使尽量给不同 LBA 选择不同的旧位置，282,828 条引用里至少 242,640 条会重复指向某个已计入的旧页，占 85.79%**。只看 `g2r0` 为 100,484 / 107,625。此量衡量全量改指需要处理的别名，未证实实际命中。

[复算](../scripts/aliases.py)在[原解码器](../../post-fork-sharing/scripts/measure.py#L32-L70)通过后，按来源身份、代次和物理页偏移去重。通过[扇区遍历](../../../evaluation/workloads/runner/source_ranges.py#L34-L74)查子根全部映射，包括基底和 ext4 已标空闲的旧块。对每种命中摘要，令 n 为新页次数，k 为父文件可选位置数，u 为这些位置中在子根原本已不可达的数量。

- [逐根表](aliases.csv)的 `offsets` 和 `retained` 分别累加 k 和 k−u。`all_retained_hits` 只计 u=0 的新页，共 240,640 次。
- 若 u=k，至少让一处旧位置重新可达。至多重新使用 min(n,u) 处。逐根求和，`min_new_offsets` 至 `max_new_offsets` 为 37,263 至 40,188 处。`min_aliases` 累加 n−min(n,u)，也覆盖多个新 LBA 竞争同一处旧位置的情况。此处的“新增”只指根可达集合变化。未跨根去重，不能换算为新增磁盘占用、旧来源延寿时间或冷读次数。

**保留原批无别名断言。** 原解码器要求增量扇区并集与逻辑扇区数相等。新协议应另验每个逻辑扇区的唯一归属、每个来源偏移的引用次数和实际可达并集。[现行压实门槛](../../../IDAX_sandbox/src/storage/shared_compact.rs#L70-L110)用逻辑 `source_sectors` 计算存活率，别名会高估占用。[搬迁](../../../IDAX_sandbox/src/storage/shared_compact.rs#L313-L337)已按槽号和页号归并，仍须验证[每个逻辑别名随迁](../../../IDAX_sandbox/src/storage/shared_compact.rs#L477-L503)，并确认旧根继续可读。计入额外日志与节点、租约、来源保留、槽位、迁移和失败回退。只有最后的根、在途 IO、映射和快照都释放后，才检查[退役绑定](../../../IDAX_sandbox/src/agentenv/broker.rs#L449-L503)及 [GC 的独占租约与最后硬链接](../../../IDAX_sandbox/src/agentenv/native_gc.rs#L266-L302)。

若后续达到机制验证条件，最小用例需让两个 LBA 同指 H。父进程退出后从同一根派生两路，各自覆盖其中一个 LBA，一路整页、一路部分扇区，再分别保存和重开原根与两个新根。逐根比对块读、文件读、DAX 来源或缓冲回退，强制迁移时核对全部别名，依次释放并核对最后租约。另在提交前拒绝、提交后未应答、同步或转换失败、根切换中断处检查回退和恢复。任何错读、误确认、跨代混淆或泄漏均停止。本轮未运行这些机制试验。
