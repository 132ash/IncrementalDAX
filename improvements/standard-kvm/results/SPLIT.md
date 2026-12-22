# 覆盖写、冷启动与私有层原地写入

2026-12-22 · [阶段验收](ACCEPTANCE.md) · [无插桩成本](TUNING.md) · [原设计](../../../docs/design/09-late-block-binding.md) · [本次文件摘要](SPLIT.sha256)

**可以让 guest 的新缓存页从首次写入起就用私有层文件作后备。** 本轮在标准 KVM 上验证了两代文件后备和隔离，仍需接通 ext4 和 OverlayBD。现有覆盖写的主要差额出现在应用写调用内。即使省掉保存时的全部页交接，也不能直接削减前面的写调用时间。

## 一、写差额在哪一段

[原计时复算](split/costs.csv)沿用同次启动的最终批次，A 为 AgentENV，C 为 `--standard-tuned buffered`。旧组合也在表中。各臂每个输入一次。时间单位 ms，整窗含打开关闭。A 的 VMM 缓存策略为 Unsafe，持久化能力未知，C 保留 durable flush，不能按相同的断电保证解读。

| 4 MiB 文件中部覆盖 2 MiB | A 写调用 | C 写调用 | A fsync | C fsync | A 整窗 | C 整窗 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 连续 512 × 4 KiB | 4.297 | 9.750 | 5.885 | 6.272 | 10.355 | 16.043 |
| 打乱同一组页 | 4.173 | 8.520 | 5.416 | 5.323 | 9.611 | 13.879 |

连续写多 5.689 ms，其中 5.453 ms 在 `pwrite` 循环。乱序写多 4.268 ms，循环多 4.347 ms，部分被同步阶段抵消。两种情况下 A、C 均为 33 次 guest 进程轻缺页、0 次重缺页。旧组合乱序写循环只有 4.900 ms，不能把 C 一次变慢视为固定税。[输入和目标](../../../evaluation/file_io/fixture.c#L229-L299)按相同顺序访问。源是先 mmap 后自然访问的共享内存，第一次读源页也算入写调用。

### Guest 函数跟踪

独立的 C 诊断只跟踪写进程。两图各保留 11,735 条记录，两核均无溢出或丢弃。[逐函数表](split/functions.csv)为含子调用、睡眠及跟踪成本的累计时间，行间存在嵌套。A 内核没有启用 ftrace，以下数据不能直接解释 A/C 之差。

| guest 调用 | 次数，连续 / 乱序相同 | 连续 ms | 乱序 ms |
| --- | ---: | ---: | ---: |
| vfs_write | 512 | 8.979 | 10.344 |
| idax_catalog_dirty | 512 | 0.092 | 0.087 |
| generic_perform_write | 512 | 8.348 | 9.612 |
| idax_cache_write_begin + end | 各 545 | 1.115 | 1.011 |
| 其中 ext4_da_write_begin + end | 各 545 | 0.835 | 0.724 |
| fault_in_readable | 33 | 0.308 | 3.259 |
| ext4_sync_file | 1 | 8.124 | 4.413 |
| 其中 file_write_and_wait_range | 1 | 7.448 | 3.870 |
| blkdev_issue_flush | 1 | 0.480 | 0.409 |

- [目录失效](../../../idaxfs/linux/idax/native_catalog.inc#L297)和[写前后处理](../../../idaxfs/linux/idax/native_cache.c#L919)的独有开销在这两次跟踪中都很小。写前后处理扣除内层 ext4 后只剩约 0.28 / 0.29 ms，不能把整个函数时间归为 IDAX。低并发下没有证据支持优先改目录锁。
- guest 的 `mm/filemap.c:4326` 在 `generic_perform_write` 中用原子方式拷入用户数据，若写入没有进展，则解锁后补齐输入页再试。多出的 33 对 begin/end 与 33 次补页一致。两次补页计数相同，累计时间相差约 3 ms。函数跟踪版的进程轻缺页是 34，不能拿它和原测 33 次逐个配对。`copy_folio_from_iter_atomic` 不在可跟踪函数中，表内 available=0 表示缺测，不能将父函数剩余时间直接算作复制。
- 同步阶段大头在发起和等待文件数据写回。写进程之外的异步 I/O、宿主调度和设备服务时间尚未独立分离。

### 宿主 KVM 退出

[独立的宿主诊断](split/ept.csv)用 CPUID 标记限定窗口，只跟踪本批子进程，按写者 vCPU 配对退出与下一次进入。四份跟踪的标记完整，所有 EPT 退出都有匹配的 fault，窗口和 guest 计时差均小于 4 µs。内核符号按锁定的 vmlinux 范围解码。表中时间为 ms。

| 图与臂 | 写循环 | EPT 次数 / 累计 | 其中 copy 非写 / 写次数 | copy 退出累计 | ≥10 µs 的 EPT 次数 / 累计 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 连续 A | 10.109 | 1,108 / 5.972 | 479 / 494 | 4.939 | 59 / 2.920 |
| 连续 C | 7.281 | 1,185 / 5.176 | 481 / 494 | 4.524 | 52 / 3.077 |
| 乱序 A | 5.745 | 1,112 / 3.864 | 479 / 497 | 3.091 | 39 / 1.872 |
| 乱序 C | 3.698 | 626 / 2.152 | 480 / 0 | 0.663 | 21 / 1.364 |

四组中，`copy_folio_from_iter_atomic` 与 `fault_in_readable` 两处非写 EPT 退出合并去重，均为 512 个 4 KiB guest 页框，与源数据页数吻合。连续 C 仅 4.4% 的 EPT 退出占其退出时间的 59.4%，其中 copy 非写的 23 次长退出占 1.932 ms。乱序 C 在 copy 处没有观察到写 EPT 退出，仍写满且两路校验正确。已存在可写映射可以避免该类退出，当前没有逐页后备状态证据判定其具体原因。非写按访问位分类，包含可能的取指，符号只定位指令，不能据此确定某个文件块。

两次 C 的 fsync 期间 HLT 到重新进入累计 2.600 / 3.933 ms，占该核窗口的大部分。这个区间可包含异步完成、调度和其他线程工作。EPT 区间也含跟踪成本、宿主缺页或调度，时间戳分辨率为 1 µs。

**诊断中 A/C 的快慢顺序反转。** 两臂都承担大量首次映射成本。当前最值得继续拆的是拷入时的源页取回、目标页首次可写、慢退出时 vCPU 是否被调度出去。不能将上表的毫秒数扣回正式成本，也不能根据四个样本推断随机访问更快或 EPT 能解释全部原始差距。下一项有区分度的证据是同窗口记录 vCPU 的调度切换和 RAM 后备读请求，保持命令、输入和访存顺序，保留长退出与未命中。

### 写回与保存交接

[全盘计数定义](../../../evaluation/workloads/runner/vm/dax_evidence.py#L141-L142)和[原始分段](split/costs.csv)显示，两次 C 冻结前均已累计写入 2,105,344 B，冻结期间各增加 28 KiB。这个计数包含元数据和其他文件。两次增量安装均为 513 页，封层的 `payload_copy_bytes` 都是 0，该字段不覆盖更早的普通写回。

| C 写者保存，ms | 冻结 | 交接 | 其中范围 RPC | 其中范围 ioctl | guest 交接 ioctl |
| --- | ---: | ---: | ---: | ---: | ---: |
| 连续 | 17.085 | 5.910 | 4.486 | 3.348 | 0.588 |
| 乱序 | 35.275 | 4.512 | 3.368 | 3.018 | 0.659 |

范围 ioctl 包含在范围 RPC 内。范围 RPC 占交接约四分之三，单独加快最后的换页只影响较小的一段。要一起减少这两项成本，需要让写回产出的有效映射清单直接参与封层，并对截断、重写、回退页做失效和补扫。冻结等待本身仍需单独看，不能按新增写入字节推算。

## 二、冷启动

[无追踪五图](tuning/measurements.csv)的 START 中位数为 A 1,018.07 ms、C 1,533.49 ms。单看请求阶段为 568.34 / 1,122.20 ms，响应后的准备为 494.43 / 423.93 ms。各列独立取中位。C 的顺读图请求长达 2.561 s，其中首次观测到 VMM 时已过 1.416 s，[约 100 ms 一次的采样](tuning/boot.csv)无法细分这个慢样本。

[乱序写图的冷启诊断](split/boot.csv)以 START 起点对齐宿主单调时钟。仅选首台 Firecracker，截断于请求返回。以下是互斥的墙钟段，串口边界只标记引导进度。

| 本次请求，ms | A | C | C 多用 |
| --- | ---: | ---: | ---: |
| 起点到 Firecracker exec | 108.815 | 149.458 | 40.643 |
| exec 到发出 KVM_CREATE_VM | 7.442 | 93.019 | 85.577 |
| 发出创建到首次 CPUID 退出 | 46.617 | 72.783 | 26.166 |
| 首次 CPUID 到首条串口输出 | 99.220 | 190.104 | 90.884 |
| 请求内首末串口写之间 | 400.663 | 449.605 | 48.942 |
| 末条输出到响应 | 25.067 | 75.783 | 50.716 |
| 合计 | 687.824 | 1,030.751 | 342.927 |

- 首次串口写之前已有 243.270 ms 差额。前两段属于宿主进程和服务启动，尤其第二段发生在创建 VM 的 ioctl 之前。同期跟踪子进程有 226 / 3 次 SSL 路径打开请求，次数和等待方向不一致。没有调用栈或服务请求边界支撑将这段归为证书处理或 KVM 内核开销。
- 请求内串口写 21,351 / 26,913 次，首末之间同时在运行 guest。不能把整个跨度算作串口成本。guest 自身日志到执行 init，连续图 335.461 / 556.980 ms，乱序图 371.561 / 502.281 ms。乱序图到 SMP 就绪已用 148.114 / 236.630 ms。guest 日志和宿主时钟分别比较。
- C 的 860 个外部中断或抢占计时器退出中，824 个可定位符号。153 个落在 `trace_event_update_all`，距首次 CPUID 306.149–395.150 ms。另有 137 个落在弱函数校验及相关符号查找函数，304.151–377.912 ms。两段高度重叠。guest 源码 `kernel/trace/trace.c:10801`、`trace_events.c:3402` 和 `ftrace.c:4326` 显示事件映射扫描与动态 ftrace 记录校验在启动期异步运行，晚期同步收尾。C 链接表有 1,163 项事件、1,328 项映射和 45,769 个 mcount 槽。A 未启用 ftrace。这组数据来自未开 guest 函数跟踪的宿主诊断。符号查找也可能来自其他调用方，退出样本不等同于均匀 CPU 抽样，两个窗口不能相加。
- A / C 的内核文件为 29.12 / 43.09 MB，HZ 250 / 1,000，延迟初始化 struct page 为开 / 关，串口运行期数量为 1 / 4。优先在独立 guest 构建中仅去掉跟踪相关配置，保留诊断构建。另在用户态拆分启动 API、配置载入和设备准备。若这两项无法解释早期差距，再分别测串口与内存初始化。尚未做配置消融，没有可承诺的节省值。

## 三、guest 可改，宿主内核和 KVM 不改

**原地的判据是同一文件对象、同一偏移。** 允许驱逐后重新调页，无需固定机器物理页。希望消除缓存页写回到另一份块数据的搬运和之后替换缓存页的工作。用户缓冲区到文件页的第一次拷入、必要的旧字节保留、持久化、写权限收回和版本发布仍存在。

[Shale §3.3](https://arxiv.org/html/2612.20824v1#S3.SS3)使用宿主 KVM 扩展。旧层首次写会把旧页拷到私有文件，重定向 EPT 后重试指令，逻辑零区可直接写。它通过 [DAX](https://docs.kernel.org/filesystems/dax.html) 绕过普通文件缓存。当前标准版本由 [Firecracker](../../../IDAX_sandbox/src/firecracker/idax.rs#L302-L316) 提供只读区间，guest 文件系统解析已封存来源、处理旧映射并为修改分配普通私有 folio。写回再经过块路径，保存时枚举范围并装回只读来源。用户态不直接编辑 EPT。

### 两代单页验证

[最小程序](../tests/inplace_slot.c)在实际宿主运行四台单 vCPU 裸 VM。父代把 4 KiB 整页直接写到第一个独立文件的非零偏移。撤槽、解除写映射、fdatasync、关闭写句柄后，以独立读句柄和模拟块表保存版本。原 GPA 改挂匿名 RAM 写入无关内容，再销毁写者 VM。两路后继都读到原值。左路只读写入触发 MMIO，测试丢弃这次两字节写并完成退出处理，随后明确执行另一次整页写，直接写到第二个文件的另一个偏移。左路同样复用 GPA、退出，右路仍读旧值，孙代读新值，错块与错 inode 均被拒绝。

复核得到 87 次标准 KVM ioctl，其中 18 次设置或撤销内存区域、16 次 KVM_RUN，两个文件各同步一次，无私有 ioctl。普通文件通过 MAP_SHARED 提供可写后备。[标准 KVM API §4.35](https://docs.kernel.org/virt/kvm/api.html#kvm-set-user-memory-region)支持文件映射和只读内存槽，写只读槽产生 MMIO 退出。这里没有依赖 KVM 自动重放被拒的指令。

这个测试只验证停止 vCPU 后变更内存槽、文件内容保留和分支隔离。块表在进程内，写者退出指销毁对应 VM，协调进程仍持有只读文件描述符。没有 Linux guest 文件系统、发布后 VMM 跨进程恢复、断电、并发 DMA 或性能结论。不能据此宣称已消除真实系统的交接。

### 接入层级与尚缺证据

1. **用户态存储与 Firecracker。** 在每个分支的可变 upper 文件预留对齐范围 P，用 MAP_SHARED 映入专用的 guest 物理页池。容量按批管理，初始不对外发布块映射。避免每 4 KiB 建一个槽或每页停机切换。池页必须可被 guest 正确管理为 folio，并与普通 RAM 分配、设备缓冲和快照导出协调。
2. **Guest ext4 与页缓存。** 在 write_begin 分配前先选合格页，让第一次成功写入直接落在 P。已有文件覆盖也要分配本代新位置，不能污染旧层。整页覆盖可省旧页读取，但短拷贝、局部写和并发读要保留未覆盖字节或安全回退。新文件可保留 [ext4 延迟分配](https://docs.kernel.org/filesystems/ext4/allocators.html)，先有 P，写回时才确定盘块 b。截断或失败可取消尚未提交的预留。
3. **写回与块索引。** 在正常提交数据的位置传递带分支、代次及范围的引用。先阻止并发修改，收回可写 PTE、处理长时固定页和设备写入，确保 vCPU、DMA 及宿主写映射都不能再改旧内容。存储取得独立引用并验证可读后，提交 b → P 并确认完成。保留 ext4 的未初始化区间转换、排序、错误传播及 fsync/flush。失败状态不明确时禁止发布。再次写入先分离版本。
4. **检查点与恢复。** 以已提交映射加失效记录生成只读来源。只有能按版本重建的页才可跳过 RAM 正文导出，复用后的 GPA 必须保存新值。冻结、块根、设备与 RAM 仍须配套发布。父进程退出后核对后继块读、自然文件读和实际 DAX 来源的文件身份与偏移。

仓库有[单槽 guest 代码](../../../idaxfs/linux/late-binding/late.inc#L125-L177)、[VMM 路由](../../../IDAX_sandbox/src/late-firecracker/late.rs#L114-L139)和[块层预留及提交](../../../IDAX_sandbox/src/late-storage/late_layer.rs#L62-L118)。它只选择新建空文件的首个 4 KiB 整页写，并限制映射、日志等条件。当前两张图都从既有文件的 1 MiB 偏移开始覆盖，合格页为零。[旧入口](../../../evaluation/checkpoint/run.py#L293-L294)所导入的 evaluation.checkpoint.late 在本工作树中缺失，旧构建也不能直接作为本轮标准版。没有改动或运行该旧入口。

[历史 W 证据](../../late-block-binding/results/BASELINE.md)中，Django g0r2 有 1,001 个整页写满、延迟分配且由直接后继重读的页，值得做首个集成验证。该数仅代表机会。沿用[已有计划](../../late-block-binding/PLAN.md)，先让验证器拒绝历史普通写回的 .pyc 反例，再核对自然产生的同一后备来源。该阶段原定录制等待和内存条件另算，不将本批零等待的裸 VM 测试替代其验收。

## 四、复核与清理

同一次宿主启动，Linux 6.19.9+，API 12，标准 KVM。沿用 [tuned 批次](TUNING.md)的构建、镜像、CPU 与 NUMA、输入摘要、实际开关和恢复核验。每台 2 vCPU、8 GiB，组上限 30.5 GiB、禁 swap。文件图均为零录制等待、自然缓存。未预热、增加 guest 等待或调整同步。单页裸 VM 另计。诊断用[复制夹具](../tests/split.py)更换二进制，原计时夹具、命令和评测入口保持不变。A/C 的同场景诊断图摘要相等，函数跟踪版 FG 单列。[样本表](split/samples.csv)保留摘要和分母。

- [宿主标记](../tests/split_guest.h)在两个窗口前后执行 CPUID，操作后才读取引导里程碑。连续图另开 cycles:G 采样，未取得可用样本。乱序图另用独立实例跟踪冷启。两种诊断都有扰动。[函数跟踪](../tests/split_graph.h)启停在两个窗口之外，但包含于整窗，故不使用诊断整窗。
- 宿主尝试在同一事件同时设置 traceon/off 两次被拒，均在 VM 前停止，改为单触发和采集端观察结束标记。首次 A 乱序运行通过，但启动跟踪文本解码失败，保留回执并在修复后重采。FG 两次设置过滤器失败，分别处理短写和不可跟踪函数，另有一次试采无法验证缓冲保留数，改用每 CPU 统计。共 10 份运行回执，8 成功、2 失败，使用其中 6 份完整诊断。两份试采与两份失败不计入表。
- 使用原审计逐图核对构建、内存、开关、父退出、RAM 标记和双路内容。三个准备目录释放前均核验空闲。全部运行回执清理成功、无强制停止，无残留进程、VM、挂载、映射、打开文件、快照句柄、ublk、控制组和跟踪实例。已释放运行目录、准备缓存、重复夹具和无用采样。仓外留约 26 MiB 私有回执和复算输入，索引 200 项，SHA-256 为 `7e31359489da82923617e82356edd897159c08c17fcfa5406abe3d7497c741f1`。
- 统一入口 test 通过 15 项，check 通过 5 图和 4 个片段。阶段及相关评测测试通过 94 项。诊断夹具重编译与实际文件逐字节一致。原六份成本回执、六份诊断和时间表在独立目录复算。未跑多任务回放、内核重编译或完整晚绑定实验。没有引入候选性能修改，原性能门槛仍未满足。

### 仓库根复算

依赖原机私有回执和同摘要的两个 guest vmlinux。历史 TUNING 的两份索引及验收文件以变更前归档复核，原摘要不改。

~~~bash
set -euo pipefail
R=improvements/standard-kvm/results
D=/data/idax-split-hr4bTRsb
V=/data/idax-tune-CL6MAGfn
out=$(mktemp -d)
for batch in "$D" "$V"; do
  sudo -n bash -ec 'cd "$1"; sha256sum --quiet -c meta/receipts.sha256' _ "$batch"
done
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.split.recompute "$D" "$V" "$out/recheck"
sudo -n diff -rq --exclude='*.py' "$out/recheck" "$R/split"
mkdir "$out/old"
sudo -n cat "$D/lock/pre.tgz" | tar xzf - -C "$out/old"
(cd "$out/old"; sha256sum --quiet -c "$R/TUNING.sha256")
sha256sum --quiet -c "$R/SPLIT.sha256"
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/standard-kvm/tests \
  evaluation/workloads/tests/{test_dax_evidence,test_fair_io,test_upstream_io,test_ram_verify}.py
gcc -std=gnu11 -O2 -Wall -Wextra -Werror improvements/standard-kvm/tests/inplace_slot.c -o "$out/slot"
timeout 10 strace -qq -e trace=ioctl,fdatasync,pwrite64,copy_file_range -o "$out/slot.trace" "$out/slot"
sudo -n rm -r -- "$out/recheck"
rm -r -- "$out/old" "$out/slot.trace" "$out/slot"
rmdir "$out"
~~~

### 独立重采

只在同一启动、原构建和原输入齐备时重采，不能复用已有目录。以下合并成功的运行步骤，准备、执行、审计和释放沿用原阶段工具。测量时曾分步执行，未为测试封装再跑一批。失败时核对准备清理回执和本批空闲状态后再处理该批的临时文件。

~~~bash
set -euo pipefail
K=/data/idax-standard-kvm-IHCqR5Uo
V=/data/idax-tune-CL6MAGfn
new=$(sudo -n mktemp -d /data/idax-split-XXXXXXXX)
tmp=$(mktemp -d)
sudo -n mkdir "$new/lock" "$new/meta"
sudo -n cp "$V/host.json" "$new/"
sudo -n cp "$V"/lock/{fixture,file_rq.ko} "$new/lock/"
for kind in split graph; do
  /usr/bin/python3 -B -m improvements.standard-kvm.tests.split build "$tmp" "$kind"
  sudo -n cp "$tmp/$kind" "$new/lock/"
  rm "$tmp/$kind" "$tmp/$kind.c"
done
rmdir "$tmp"
sudo -n /usr/bin/python3 -Bu -m improvements.standard-kvm.tests.split series "$new" "$K" "$V"
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.split.recompute "$new" "$V" "$new/export"
~~~
