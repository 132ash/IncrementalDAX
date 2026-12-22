# 标准 KVM 小样的等待与文件版本切换

2026-12-22 · [同机复测](PARITY.md) · [十次运行的分段](bottlenecks/intervals.csv) · [离线复算](bottlenecks/recompute.py)

**这组小样最值得先解决的是冷启动和保存后的等待。** 组合版五次运行合计比 AgentENV 多 9.502 s，其中冷启动阶段就多 7.112 s。写调用有可测的局部差距，五次写窗合计只多 9.253 ms。把共享文件的写时分离移到 KVM，不能据此预期消除秒级差距。

## 一、9.502 秒差在哪里

仅取最终同图的 `upstream` 与 `combined`，每种输入每臂各一次。每次都启动一个新的根 VM、准备文件、保存两次、派生写者与两个读者。两读者并发恢复，依次读文件。算时间时合并重叠事件，按五图合计，单位为秒。正差表示 IDAX 多耗时，负差表示节省。取整前每行回执都逐纳秒闭合。

| 互斥区间 | AgentENV | IDAX | 净差 |
| --- | ---: | ---: | ---: |
| START，含启动请求及准备 | 5.916 | 13.028 | +7.112 |
| 建立文件、缓冲区与元数据 | 0.947 | 2.512 | +1.565 |
| 首次快照 create | 5.245 | 3.095 | −2.150 |
| 首次 SNAPSHOT 结束到 RETIRE 开始 | 0.217 | 2.466 | +2.249 |
| 写者 FORK | 3.276 | 0.848 | −2.428 |
| 写窗，含 fsync | 0.027 | 0.036 | +0.009 |
| 写者恢复后至保存前的其余时间 | 0.364 | 0.963 | +0.599 |
| 增量快照 create | 0.511 | 0.663 | +0.151 |
| 增量 SNAPSHOT 结束到 RETIRE 开始 | 0.214 | 0.705 | +0.492 |
| 两次 SNAPSHOT 内除 create 外的核验等 | 0.095 | 0.140 | +0.045 |
| 两读者 FORK，从最早发起到最后完成 | 0.967 | 1.056 | +0.088 |
| 两读者的实际读窗，含打开、映射与关闭 | 0.229 | 0.082 | −0.146 |
| 双路恢复结束到首次退出事件前的其余时间 | 0.572 | 1.804 | +1.232 |
| 三波 RETIRE，并发退出只计一次 | 3.464 | 3.822 | +0.358 |
| 波间检查、释放与首尾剩余时间 | 0.125 | 0.452 | +0.326 |
| **全流程** | **22.169** | **31.672** | **+9.502** |

这里的文件读窗含三种读和两种批量写后的内容校验，A 在打乱读上的长耗时影响合计。写窗包含三次单页更新和两次 2 MiB 覆盖。五次都冷启动使启动开销占比很高，长任务只启动一次时权重会变。写者 FORK 中 A 有一次 1.689 s，其五次中位 587 ms，前面三轮 15 次中位只有 166 ms。不能将本批总差或恢复优势外推到真实 rollout。

### 冷启动和保存后的间隙

- [启动请求](../../../evaluation/workloads/runner/runtime.py#L86-L94)从发出 `start --cold` 至接收并登记响应，合计多 5.071 s。其后的[准备](../../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py#L473-L561)多 2.041 s，包含命令执行、能力检查、shell、envd 和设备核验等。两段在五对中都更慢。现有边界不足以把请求内的差额分给存储启动、guest 引导或服务握手。
- 首次 create 省 2.150 s，保存事件结束到退出事件开始却多了 2.249 s。把首次 SNAPSHOT 整段和随后间隙一起算，A 5.508 s，IDAX 5.624 s。两个相邻区间的差额抵消，不足以证明工作被推迟到了下一段。
- [引擎在 RETIRE 记起点前](../../../evaluation/workloads/runner/engine.py#L266-L280)已执行 [Timing.retire](../../../evaluation/file_io/timing.py#L34-L41)。A 读 RAM 标记，C 通过 [g.state](../../../evaluation/file_io/guest.py#L14-L50) 另外检查 ioctl、磁盘、挂载、内存和开关。组合版四个有成对内部采样点的间隙，采样跨度 304–609 ms，服务 cgroup 只消耗 6–51 CPU ms。第五个间隙只有一个点，A 各段没有可相减的点。观测与等待、外部进程工作均可能有关，无法归为某个函数或磁盘 I/O。
- [夹具逻辑](../../../evaluation/file_io/timing.py#L20-L58)还包括上传、启动 guest 命令、版本检查、摘要计算和 C 的来源驻留核验。这些时间都进全流程。A/C 的 guest、根盘策略和检查量不同，整段差距无法充当某一条读写指令的代价。

### 局部瓶颈的性质

| 指标 | 能从数据确定什么 | 怎样区分结构成本与实现问题 |
| --- | --- | --- |
| 顺序和随机读 | 组合版首路顺读 6.03 ms，右路 8.62 ms，O 为 25.02 / 4.46 ms。组合版首路 mmap 慢于 A，右路快于 A。打乱读两路均比 A 和 O 快 | 共享同一宿主文件页后，各 VM 仍需自己的文件索引和二级翻译。mmap 还需 guest PTE。预填的长度、请求次数与同步等待属于实现选择。打乱读已不走顺序快捷路径。单次慢值不能证明热读存在固定下限 |
| 连续和随机写 | 两种覆盖的写调用分别比 A 多 3.68 / 5.35 ms，fsync 分别少 0.28 / 多 1.91 ms | 私有缓冲、脏范围跟踪和块写回是当前路径的步骤，A 也有缓冲和块写。不能把共同成本全算作 IDAX 的额外代价。写窗还包含输入区首次触页与新页分配。写前未预读旧目标，计数关闭，没有证据说明发生了 512 次旧页复制 |
| 增量保存 | 从本批初始 sequential 的 334.62 ms 到组合版 133.15 ms，A 为 104.70 ms。两批样本数分别为 15 与 5 | 空闲报告 130.94→0.70 ms、扫描 79.13→9.69 ms，证明之前的大头可通过实现优化。仍需得到一致的磁盘、RAM、设备状态。组合版冻结 25.60、RAM 导出 26.70、重算摘要 34.49 ms。原生块检查点调用约 2.01 ms、交接约 3.00 ms。各项中位独立且部分嵌套，不能相加或当作相对 A 的净差 |
| 双路恢复 | [两路可执行](parity/forks.csv)中位 A 152.62 / 152.00 ms，IDAX 150.73 / 150.25 ms。完整双路墙钟中位 A 173.66 ms，IDAX 205.69 ms | 代次与隔离必须验证。可执行以后还有[网络和设备检查](../../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py#L607-L616)、[RAM 与 DAX 验证和驻留观察](../../../evaluation/workloads/runner/engine.py#L154-L171)。可能有同波排队，现有数据不能分配到每项。继续扩大 EPT 预填优先级低 |

[最终顺读的 VMM 退出计数](parity/forks.csv#L152-L157)还显示，O 左路的 read 类预填累计 22.20 ms，组合版为 1.54 ms，另有文件建议 0.92 ms。右路 O 为 0.78 ms，组合版 1.54 ms 加 0.12 ms。计数覆盖整个 VM，不能直接从读窗中扣减。右路差距仍需拆出 guest 解析、注册、跨层通知和调度，不能全归给文件预读。首路和右路指同一保存点的两个 VM，并非同一进程的两次访问。IDAX 右路开始前 1,024 页全驻留，A 无对应坐标。

## 二、同一文件页如何从旧层变成新层

本次分析的是显式 `--standard-combined buffered`。**宿主内核使用标准 KVM，guest 内核、Firecracker、AgentENV 和宿主存储服务都有改动。** buffered 只描述 RAM 快照下层的读取方式。常规 C 与标准宿主候选的开关区别见[生效清单](../../STATUS.md)。[原定制 KVM](../../../idaxfs/linux/host-kvm/kvm-source-mapping.patch#L67-L157)曾在二级缺页修复后协助预取。标准路径保留硬件 EPT 和标准预填，[本批观测](parity/ioctls.csv)未使用私有 ioctl。

设父代保存的文件页为 q，左右两分支读同一页。左分支只改 64 字节，右分支仍须看到原值。图中箭头指数据来源或版本变化，省略非关键元数据。

~~~mermaid
flowchart TD
    F["guest 的同一 inode 与文件页号 q"] --> T["ext4 查盘块，当前版本索引查来源"]
    T --> D["guest 只读设备页，记录在 i_pages"]
    D --> W["Firecracker 只读 GPA 窗口"]
    W --> O["KVM EPT 映射到祖先文件页"]
    D -->|左分支局部写| P["左 VM 的普通私有 folio"]
    P -->|ext4 写回| B["virtio-blk 和 ublk"]
    B --> U["左分支的可写 OverlayBD 上层"]
    U -->|冻结与原位封层| N["新版本索引，q 指向新封存来源"]
    N --> C["左分支后继通过只读窗口共享新版 q"]
    R["右分支和旧根恢复"] --> O
~~~

1. **按块找旧值。** guest 的 [ext4 与块版本解析](../../../idaxfs/linux/idax/native_block.inc#L145-L193)将文件偏移转换为逻辑盘块，再由版本根查找不可变来源及偏移。这里的“文件”在宿主通常是存放块数据的层文件，不按 guest 路径打开一份同名文件。洞、未对齐或可变范围不能任意直映，必要时走正常路径。
2. **建立只读共享。** [Firecracker](../../../IDAX_sandbox/src/firecracker/idax.rs#L301-L313) 把一段 guest 物理地址注册成只读 memslot，再把[已验证来源的文件区间](../../../IDAX_sandbox/src/firecracker/idax.rs#L457-L493)映射到相应宿主虚拟地址。guest 为窗口[建立设备页描述符](../../../idaxfs/linux/idax/page_map.c#L137-L145)，在 [inode 的 i_pages](../../../idaxfs/linux/idax/native_cache.c#L1424-L1447) 可存放指向设备页的条目。KVM 为每台 VM 建立 GPA 到宿主页的翻译。宿主只读文件页可跨 VM 共享，无需为文件正文再建立一份普通 guest 缓存。[pread](../../../idaxfs/linux/idax/native_cache.c#L1120-L1136) 仍将数据拷到应用缓冲区，[mmap 读](../../../idaxfs/linux/idax/native_cache.c#L1251-L1308)可直接装 guest 只读 PTE。
3. **修改先改变 guest 文件页的归属。** [ext4 标记可能改写的范围](../../../idaxfs/linux/patches/linux-filesystem.patch#L1055-L1065)以免稍后重新选择旧值。对已安装的共享页，[局部写](../../../idaxfs/linux/idax/native_cache.c#L1012-L1058)将旧 4 KiB 拷入普通 guest folio，替换文件缓存项并更新或撤销相关 guest PTE。合格的[整页对齐覆盖](../../../idaxfs/linux/idax/native_cache.c#L919-L962)可以摘掉旧项直接写新页。尚未安装旧页时按普通 ext4 规则处理。共享可写映射的[写故障](../../../idaxfs/linux/idax/native_cache.c#L1322-L1331)也在 guest 分离。进程自己的 MAP_PRIVATE 写入不会发布为文件变化。
4. **写回和封层是不同时间点。** 私有页通过 ext4、virtio-blk、ublk 和 [idax-native](../../../idaxfs/src/bin/support/native.rs#L174-L211) 写入该分支的可写上层。fsync 不会把它变成公开的只读来源。[保存时](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L345-L416)冻结文件系统、封存上层、发布新版块根，后续写用新的私有上层。封存保留正文 inode 并检查没有复制正文。符合条件的干净页可以[交回只读设备页](../../../idaxfs/linux/idax/native_cache.c#L1489-L1516)，其余按条件回退。[恢复时](../../../IDAX_sandbox/src/agentenv/broker.rs#L691-L715)验证事务与根代次再解冻。普通写页的物理页不会自动沿用为新层的宿主页，另见[尚在探索的延迟块绑定](../../../docs/design/09-late-block-binding.md)。

[历史 512 MiB 文件实验](../../shale-comparison/results/ACCEPTANCE.md#L33-L43)提供了直观证据。覆盖中间 256 MiB 后，131,072 页的逻辑盘块号均未变。两个后继读取时，首尾各 32,768 页仍来自祖先，中间 65,536 页来自新封存层，每个对应页都在两个 VM 间同帧。该历史实验验证机制，不作为当前组合版性能样本。

## 三、与 Shale 的区别

对比论文的 [virtio-pmem 读路径](https://arxiv.org/html/2612.20824v1#S3.SS2)、[首次写故障处理](https://arxiv.org/html/2612.20824v1#S3.SS3)和[封层](https://arxiv.org/html/2612.20824v1#S3.SS4)，不把 Shale-blk 或仓内原型当成相同实现。

| 问题 | Shale 的 pmem 路径 | 当前 IDAX 标准 KVM 路径 |
| --- | --- | --- |
| 谁理解版本 | VMM 组合索引与 KVM 的 LOWER / UPPER 区间 | guest 的文件页与块根解析，宿主服务维护可写上层和已封存版本 |
| 首次改写非零共享页 | 针对同一 pmem GPA 的写故障先进入 VMM，复制原页或连续批到私有稀疏文件，KVM 改绑 EPT 后重试写入 | guest 可以先分辨局部更新和整页覆盖。文件偏移改指普通 guest RAM 页，旧只读窗口保持只读 |
| 同一偏移再写 | 已私有区间直接访问上层，预置逻辑零区无需搬旧值 | 继续使用私有缓存页，按块写回当前上层 |
| 需要付出的成本 | 宿主 KVM 扩展、来源路由与符合条件的首次提升 | guest 内核改动、私有页分配、块写回、版本对齐与交接 |

双方都能使用 EPT、共享不可变页并在封层后供后继复用。关键区别是**在哪一层决定写到哪里**。IDAX 可以利用整页写语义省去旧正文搬运，但仍要付出缓冲写回成本。本批速度对照为 AgentENV，完整 Shale 同机配对仍为 [0/10](../../shale-comparison/results/ACCEPTANCE.md#L7)，不能判定哪种设计更快。

## 四、什么证据会改变优先级

1. 若目标是缩短本次短链，先把冷启动请求分成存储、VMM、guest 和服务就绪。首次保存后在两臂执行同一条只读标记命令，独立记录额外状态检查，仍保留全部核验和原先的退出顺序。原成绩不扣除任何等待。
2. 若目标是长链多次分支，优先分解增量保存的冻结、导出、摘要发布，以及双路 shell 就绪后的核验和排队。先看同波最晚完成和首工具反馈，避免将一次冷启动按每次 fork 重复计算。
3. 若目标是高频写，单独测当前未预读写者的脏范围登记、私有页分配、输入首次触页与块写回。只有确认某一段是大头才决定是否需要新的写入架构。现有[流式摘要对照](../../version-reclamation/results/MEASUREMENTS.md)也提示，减少一个阶段的开销不保证整链收益。

## 复算与边界

只读取已停止的回执，未新增 VM、性能试验、真实任务或部署改动。先核对[原批次](PARITY.md)索引和图摘要，再比较下列导出。CSV 中 `cold_request_ns` 至 `barriers_release_ns` 是互斥墙钟区间，后三列为首次保存后间隙内部的辅助采样，不能再相加。空白代表采样不足。

~~~bash
set -eo pipefail
Q=/data/idax-agent-parity-EaF9yqjU
S=improvements/standard-kvm/results
sha256sum --quiet -c "$S/PARITY.sha256"
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$Q"
sudo -n /usr/bin/python3 -IB "$S/bottlenecks/recompute.py" "$Q" | diff -u "$S/bottlenecks/intervals.csv" -
~~~
