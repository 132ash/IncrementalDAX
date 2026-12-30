# DAX 预读与混合读取验收

2026-12-30 · 工程批 vrItVnUW、PzxjmHXN · 工作树 `9f240eb2` 及本机改动 · [计划](../PLAN.md) · [旧版对照](../../shared-reads/results/ACCEPTANCE.md)

**[当前默认配置与回退](#默认配置与回退)** 见文末。以下保留各阶段当时的结果和判断。

**两轮机制通过。** 两台后继仍共享全部 23,055 个有封存来源的样例数据页。显式预读触发 IDAX 宿主准备请求，私有数据的 8 MiB 顺序扫描恢复批量读取。下面的机制样例带探针，整图计时另用无探针批次。

**补充验收 GVhnX3OW。** [分散写入与 C4 内存分析](ANALYSIS.md)补测同一文件的两处写入。样例内容与隔离通过，未改页零插入未达标。只改第 0、96 页时，显式预读提前给中间 95 页建了普通缓存。原两轮通过范围仅限原样例。此前“已确认的私有数据”表述过宽，普通预读还会接收没有装入共享项、又未确认为空洞的偏移。[复算表](gaps.csv)单独保留，内核与计时口径不变。

## 生效范围

[实验补丁](../../../idaxfs/linux/idax/standard-kvm/dax-readahead.patch)叠加在 [shared-reads](../../../idaxfs/linux/idax/standard-kvm/shared-reads.patch) 上。仅在显式选择 `standard-kvm-dax-readahead` 及其派生版时编入。目标是让只读共享的完整页保持零普通缓存插入，同时让已确认的私有数据能批量读取。

| 入口 | 如何判断来源 |
| --- | --- |
| 普通缓冲读、向量读、经管道的复制 | ext4 的 `read_iter` 继续通过 IDAX 解析封存块。继承有界管道缓冲、完整页分段和空洞读零 |
| 文件映射缺页 | 保留原缺页窗口和写隔离。预读期间出现共享项时，重新进入 IDAX 缺页处理，避免创建普通页 |
| 自动顺序预读、映射预读和三类显式预读 | 在同一个 Linux 预读窗口里先走 `idax_catalog_activate`，与上述入口共用 `catalog_activate_range`。解析先于普通页分配和共享失效锁，避免在持锁时升级锁 |
| 共享与私有交错 | 检查版本、绑定、脏区间和连续偏移，按最多 512 页一段向宿主提示连续共享区间。通用预读跳过共享项和确认的空洞，对剩余普通数据页按连续段提交块读。出现共享项竞争时，缓冲读回到共享读取路径重查 |

预读提示不记作成功读取，也不能证明每个宿主页都已驻留。单页可直接按需映射。保留原来的尾页、旧式非混合 VMA、未支持布局和直接 I/O 语义。直接 I/O 不依赖普通文件缓存。文件系统验证所用的特殊读取不参加本次推测性预读优化。未验证任意文件系统、破坏性并发写入和断电恢复，也未保证写入相同字节时避免写时复制。

## 双分支结果

沿用 Django 镜像作为 ext4 测试环境。两组均使用 I、1 vCPU、4 GiB 每台、12 GiB 组限、NUMA 0、CPU 8 至 54 偶数核，buffered、guest expedited、indexed 交接。核对父退出、恢复、分支、RAM、FLUSH、KSM 关闭和服务释放。

| 锁定项 | SHA-256 |
| --- | --- |
| 上一版共享读取 | `4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e` |
| DAX 预读 | `755ebc3ae7865aff599cb193111f9c1593ac26e7d08f41ae92b8215b03f5bfdd` |
| 增加顺序读回收 | `49c45441166c6056d13c82702c6ebd7d1f21c30568e0122f5a708670b40752c5` |
| 相同的 file_rq 探针 | `3efc522e08f9d68f43f5ef6181e433fa9a047cbf6df6f1dc75093dc79ecfde33` |
| 同一镜像清单 | `63e2e4d9ac42c73b2504606f895d6030d735885e9c0bacc8a2add11c86166771` |
| 共享及隔离测试图 | `a4c5ca7497ef2c8cb3cc30b7d814879b3b16a48831c797e4aca7430d32db23d0` |
| 预读和扫描测试图 | `a4e8adde5808174d947e412fb9a935140cfaf923ddf71e6cf17d9151b13aed5f` |

1. [共享页原样例](../../shared-reads/tests/guest.py)复用 EHYtltIK 的最终版回执，新版跑一次。[逐文件表](pages.csv)两版每路各读 23,056 页，含一个空洞。两路三次观察到相同源物理帧的有 23,055 页，读取插入普通源页为零。左路修改四页，仅新增这四页，右路仍为零。六个复制目标仍有每路 1,536 个普通页。
2. [预读和扫描样例](../tests/guest.py)对两版各跑一次。[复算结果](scan.csv)中，左右分支的 fadvise、madvise、readahead 调用期间，IDAX 设备准备批次增量从 0、0、0 变为 3、1、1。含 16 页空洞的稀疏文件增量为 2。对混合文件，左路修改第 73 页后发出两批，右路未改时发出一批。核对内容与文件号、代次和偏移，只有左路第 73 页发生普通页插入。
3. 每路对新建未封层文件直接写入 8 MiB，然后以 64 KiB 缓冲读做摘要，无显式预读。两版每路均缓存 2,048 个私有数据页，摘要一致。左路耗时 282.7 → 17.8 ms，右路 324.0 → 19.0 ms。相应 guest 根盘完成的读请求数为 2,516 → 1,165 和 2,516 → 802。根盘计数包括同一时间的其他读取。单次带探针观察只验证路径，不推算稳定吞吐。

初次制备遇到镜像服务配置不兼容，改为只读挂载后恢复。一次样例命令因无法检查 root 所有的目录在派发前被拒，改用相同权限核验。旧复算器假设全机交接总量等于样例文件页数。本次全机交接 3,342 页，逐文件查到 3,328 个样例热页和另一文件的 14 页。现[复算器](../../shared-reads/tests/verify.py)同时核验每个样例热页、保存后移除集合和全机交接总量。旧表复算逐字节不变。三个实际派发的样例均通过。

## 后续验证

[首轮 C4](../../../evaluation/test1-e2e/c4/batches/n8FhoSpj/ACCEPTANCE.md)中批量读取恢复后时延接近原 D，但峰值升至 9.311 GiB。按[后续计划](../FOLLOWUP.md)独立验证普通干净页保留的影响。PzxjmHXN 只增加[已读普通页回收](../../../idaxfs/linux/idax/standard-kvm/dax-scan.patch)。

文件至少 2 MiB、请求至少 128 KiB 或连续续读至少一页时，缓冲读入口检查是否有写者或映射。排除直接、非阻塞、已有明确缓存策略等特殊请求。只尝试回收本次完整消费的普通页，拿不到页锁就跳过。复用 `mapping_evict_folio` 的脏、写回和引用检查，跳过映射和可能被固定的页。不会发起写回，不调用区间失效，不清除 IDAX 项。未预测未来复用，重复扫描大文件可能增加读量。

两项样例各跑一次，按相同图复算。读取普通源页仍是零插入，23,055 页同帧，左改四页，右路零插入。混合文件仍只有写者新增第 73 页。三个显式入口均在访问前测到准备批次，批数受连续区间影响。两路私有扫描中各有 2,048 个普通页插入，各移除 2,029 个，前两版同一窗口为零移除。两路扫描 45.9 和 18.3 ms。热页指标不代表虚机归还给宿主的物理量，端到端结果见[独立计时](../../../evaluation/test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md)。

## Linux 自动预读对照

2026-12-30 · 工程批 2C6abRPw · 验证恢复 Linux 自动预读能否消除私有扫描时延退化，同时保留共享读。独立[构建器](../../../evaluation/setup/native_ra_build.py)从共享读取版单独恢复原 `mm/readahead.c`。保留 `copy_splice_read`、共享来源解析、显式 WILLNEED 保护，未加入 DAX 预读补丁和读后回收。构建为 `6cbe5a60d430a7ee4dadef84c71bbfe34cdbfaaf500983634e6ee3feac2fe3cb`，原 Linux 预读文件 SHA-256 为 `175dd500106cd731768897b9bffd3399c519b481921e40ca7e4ce58868ebb851`。沿用上述两张双分支图、配置、镜像和探针。

两项各一次，内容与隔离通过。[源页表](native-pages.csv)每路仍有 23,055 个同帧数据页，普通源页零插入，左路只新增四个修改页。六个复制目标合计每路 1,536 页。[扫描表](native-scan.csv)中两路 8 MiB 顺序扫描为 17.30、14.67 ms。原共享读取版为 282.73、324.05 ms。两路各插入 2,048 页，未移除。按[读返回窗口](ANALYSIS.md#先分清两种读取)计算，自动预读最多领先 48 页，与 DAX 预读版相同。三个显式入口没有发出新的宿主准备提示。这个对照说明恢复普通批量读取足以解决该样例的时延回退，未验证通用自动预读绕过未安装共享项的所有情形。保留为对照，不切换默认。整图另见 [C4 独立批](../../../evaluation/test1-e2e/c4/batches/xYcqxhTg/ACCEPTANCE.md)。

按[安装说明](../../../evaluation/setup/README.md#idax-的-dax-预读实验)准备，`J` 为新的仓外私有目录。沿用下一节的 `W`、`X`。若保留 2C6abRPw 的原始回执，只执行两个报告命令。按首列选取本次构建，历史行沿用旧表。

~~~bash
sudo -n evaluation/run.sh init "$J/guest" --guest 1x4096 --standard-native-ra buffered --guest-expedited
evaluation/run.sh prepare "$J/guest" C django
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh dax-readahead "$J/guest" scan
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh shared-reads "$J/guest" expanded
evaluation/run.sh dax-readahead-report "$W/before/reads/scan" "$J/guest/reads/scan" | awk -F, 'NR==1 || $1=="standard-kvm-native-ra"' | cmp - improvements/dax-readahead/results/native-scan.csv
evaluation/run.sh shared-reads-report "$X/final/reads/expanded" "$J/guest/reads/expanded" | awk -F, 'NR==1 || $1=="standard-kvm-native-ra"' | cmp - improvements/dax-readahead/results/native-pages.csv
~~~

两次均确认 VM、服务、快照、挂载、映射、句柄已释放。核对 15 组硬链接后删除本批制备与运行目录。保留忽略目录中的安装件和仓外的精简回执。

## 共享尾页与减少重复查询

2026-12-30 · 工程批 2cFrBrsN · [共享读取补丁的派生版](../../../idaxfs/linux/idax/standard-kvm/light-read.patch) · [构建](../../../evaluation/setup/light_read_build.py) · [无探针 C4](../../../evaluation/test1-e2e/c4/batches/gOuhHhid/ACCEPTANCE.md)

在 Linux 自动预读对照上，目标是省掉查询和普通源页分配，保留原预读窗口、共享读取和写隔离。内核构建 `ab4a3c18d1af73d5c5f7ac9cdd217ea568dfe2eccb47bd0db1ab94beac160549`。沿用上一节配置、镜像和探针，核验 `mm/readahead.c` 摘要未变，无读后回收。

- 缓冲读先检查当前代次的驻留或脏前缀。未使用短读优化、也没有额外流式前瞻时，让激活路径做一次块查询。请求完全落在本代已排除旧来源的写区间时，省去旧块解析、临时区间表和来源注册。保留文件页复核、空洞处理和实际读盘。带分散写位图的区间仍逐段检查，导出和真正的前瞻仍查块表。
- 对未改动且具有完整封存块的文件尾部，用内核现有只读窗口，按请求和 EOF 截断实际复制长度。持有来源引用，在获得窗口后复查代次、文件大小、修改状态和缓存槽，释放锁后才向迭代器复制。普通页已存在、来源缺失或状态改变时走原路径。未输出设备页给管道，未将部分尾页映射给用户。

**门槛与实测。** 旧版新增 1 个尾页样例，新版 3 个样例各执行一次，均完成保存和两路恢复，校验内容、分支隔离、FLUSH、资源清理。没有重复挑选结果。

| 证据 | 原生自动预读版 | 本版 |
| --- | ---: | ---: |
| [三文件尾页](tails.csv)两路读取新增普通源页 | 6 | 0 |
| 随后左路各修改末尾三字节，左 / 右路新增普通源页 | 0 / 0，使用已有页 | 3 / 0 |
| [整页读取](light-pages.csv)同一物理帧 / 可共享数据页 | 23,055 / 23,055 | 23,055 / 23,055 |
| 读取普通源页、左路改写新增、每路复制目标 | 0、4、1,536 | 0、4、1,536 |
| [私有扫描](light-scan.csv)每路新增 / 移除页 | 2,048 / 0 | 2,048 / 0 |
| 两路 8 MiB 扫描耗时 ms | 17.30、14.67 | 15.15、43.73 |

[尾页图](../tests/tails.py)摘要 `c135402c30e0888c36097fbb8807c0f9c9529f5d7a2c5251f1c2740063aab090`。父代直接写入 1,536、12,800、81,408 字节文件，未产生普通缓存。后继通过 pread、sendfile、非对齐尾读、越过 EOF 的请求及写后重读核验。观测的是源文件页插入，未单独测尾页的宿主物理帧。整页物理帧对应上一节原图。扫描右路本次较慢，两路均有批量读，未从单次样例推算吞吐。没有为查询省时单独加计数，端到端计时同时包含两项改动。

原有未安装共享项与[分散写入](ANALYSIS.md)的保守回退未改。直接复制仅覆盖已解析且未改写的封存尾部，不保证映射文件、所有混合读、并发截断或断电恢复。保留为显式内核，选择 `--standard-native-ra` 即可回退。实际成本与继续条件见[整图验收](../../../evaluation/test1-e2e/c4/batches/gOuhHhid/ACCEPTANCE.md)。

**复算。** 在仓库根按[安装说明](../../../evaluation/setup/README.md#idax-的-dax-预读实验)准备。令 `L` 为新工程批，`J` 为上述 2C6abRPw；已有回执只执行三个报告命令。没有旧回执时可用本次 `before` 按上一节相同的扫描和整页命令另取旧版对照。复算表按首列只保留新增行。

~~~bash
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
for pair in before:native-ra guest:light-read; do
    dir="$L/${pair%:*}"
    sudo -n evaluation/run.sh init "$dir" --guest 1x4096 "--standard-${pair#*:}" buffered --guest-expedited
    evaluation/run.sh prepare "$dir" C django
    "${pin[@]}" evaluation/run.sh dax-readahead "$dir" tails --tails
done
"${pin[@]}" evaluation/run.sh dax-readahead "$L/guest" scan
"${pin[@]}" evaluation/run.sh shared-reads "$L/guest" expanded
evaluation/run.sh dax-readahead-report "$L/before/reads/tails" "$L/guest/reads/tails" --tails | cmp - improvements/dax-readahead/results/tails.csv
evaluation/run.sh dax-readahead-report "$J/guest/reads/scan" "$L/guest/reads/scan" | awk -F, 'NR==1 || $1=="standard-kvm-light-read"' | cmp - improvements/dax-readahead/results/light-scan.csv
evaluation/run.sh shared-reads-report "$J/guest/reads/expanded" "$L/guest/reads/expanded" | awk -F, 'NR==1 || $1=="standard-kvm-light-read"' | cmp - improvements/dax-readahead/results/light-pages.csv
~~~

检查两组运行层和制备目录空闲、硬链接归属、服务退出与持久性回执，删除临时内核树和两组运行及制备层，撤销临时 ACL。保留安装件和仓外精简回执。未重跑正式三图或历史全量。

## 保存时报告空闲小块

2026-12-30 · 工程批 t7kxNJMU · [内核补丁](../../../idaxfs/linux/idax/standard-kvm/free-report.patch) · [构建器](../../../evaluation/setup/free_report_build.py) · [独立 C4 验收](../../../evaluation/test1-e2e/c4/batches/xAnwZB8T/ACCEPTANCE.md)

上一版两次保存的 RAM 合计比原生自动预读版多 296.22 MiB，触发一次独立的保存优化。目标是减少已经空闲但仍被保存的内存，核验现有共享、写隔离和时延。构建 `2b89624aa4ad0d0d1daa249d0c7d983ba8e034d431a95ba9799a7aa4f9f4921c` 在 light-read 上只改 guest 空闲页报告。仅此显式安装的非清除保存窗口启用，日常后台报告、自动预读、DAMON 和磁盘同步不变。

原系统的空闲页报告门槛是 order 6，即连续 64 页。本版在原 `checkpoint_flush` 期间，也让原来的 worker 从设备支持的较小阶开始遍历伙伴系统中**已经空闲**的块。保留原水位、隔离和归还、最多 16 轮、错误回退和最终暂停时的宿主页表核验。没有新加同步、等待、清除或扫描文件缓存。报告成功的页数含重复报告和本来就没有宿主物理页的范围。它不能直接换算成少保存的字节。

**三项各一次，均通过。** 使用上一节相同配置、两路图、探针和冷态核验。[尾页](free-tails.csv)读取零插入，写者只新增三页。[整页](free-pages.csv)仍有 23,055 个同帧页，普通源页零插入，6 个目标共 1,536 页，写者只新增四页。[私有扫描](free-scan.csv)各新增 2,048 页、零移除，左右路 34.93 和 14.07 ms。三张图分别对照 2cFrBrsN 原回执。尾页、扫描、整页样例的 RAM 导出量从 245.89、250.08、379.51 MiB 变为 245.89、246.04、379.52 MiB。小图中未见一致降幅，整图单独计量。

`E` 指向新增批，`L` 指向上一节原批。按[构建说明](../../../evaluation/setup/README.md#idax-的-dax-预读实验)准备，保留回执时只执行报告命令。报告会核对两版完整表，仓内按首列保留本版行。

~~~bash
sudo -n evaluation/run.sh init "$E/guest" --guest 1x4096 --standard-free-report buffered --guest-expedited
evaluation/run.sh prepare "$E/guest" C django
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
"${pin[@]}" evaluation/run.sh dax-readahead "$E/guest" tails --tails
"${pin[@]}" evaluation/run.sh dax-readahead "$E/guest" scan
"${pin[@]}" evaluation/run.sh shared-reads "$E/guest" expanded
evaluation/run.sh dax-readahead-report "$L/guest/reads/tails" "$E/guest/reads/tails" --tails | awk -F, 'NR==1 || $1=="standard-kvm-free-report"' | cmp - improvements/dax-readahead/results/free-tails.csv
evaluation/run.sh dax-readahead-report "$L/guest/reads/scan" "$E/guest/reads/scan" | awk -F, 'NR==1 || $1=="standard-kvm-free-report"' | cmp - improvements/dax-readahead/results/free-scan.csv
evaluation/run.sh shared-reads-report "$L/guest/reads/expanded" "$E/guest/reads/expanded" | awk -F, 'NR==1 || $1=="standard-kvm-free-report"' | cmp - improvements/dax-readahead/results/free-pages.csv
~~~

成本回执在冷启动和终验已有的状态核验中读回累计成功报告页数。T5 的两个后继必须相同，T9 的三个后继也必须相同，第二次增量需减去 T5。对照 `ram_dirty_bytes - ram_zeroed_bytes` 与包含头部、索引和尾部的完整 RAM 导出量。保持显式选项，退回 light-read 恢复原报告范围。样例的 VM、服务、句柄、挂载与映射均已退出或释放。核对硬链接后清理运行、制备和编译目录，撤销 ACL。仅保留安装件和仓外回执。

## 复现与复算

在仓库根按[构建说明](../../../evaluation/setup/README.md#idax-的-dax-预读实验)准备安装和镜像服务。下面的 `W` 和 `U` 分别指向新的仓外私有目录。运行服务须有目录穿越权限。准备、执行和复算均通过统一入口。

~~~bash
for pair in before:shared-reads new:dax-readahead; do
    batch="$W/${pair%:*}"
    sudo -n evaluation/run.sh init "$batch" --guest 1x4096 "--standard-${pair#*:}" buffered --guest-expedited
    evaluation/run.sh prepare "$batch" C django
    sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh dax-readahead "$batch" scan
done
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh shared-reads "$W/new" expanded
sudo -n evaluation/run.sh init "$U/new" --guest 1x4096 --standard-dax-scan buffered --guest-expedited
evaluation/run.sh prepare "$U/new" C django
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh dax-readahead "$U/new" scan
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh shared-reads "$U/new" expanded
~~~

复算只需保留的回执。令 `X` 指向 EHYtltIK，`W` 指向 vrItVnUW，`U` 指向 PzxjmHXN。新机没有 EHYtltIK 时，另对上面的 `before` 运行同一 `shared-reads` 命令，使用其 `reads/expanded` 作对照。两组图、探针和文件偏移均按回执核验。

~~~bash
evaluation/run.sh shared-reads-report "$X/final/reads/expanded" "$W/new/reads/expanded" "$U/new/reads/expanded" | cmp - improvements/dax-readahead/results/pages.csv
evaluation/run.sh dax-readahead-report "$W/before/reads/scan" "$W/new/reads/scan" "$U/new/reads/scan" | cmp - improvements/dax-readahead/results/scan.csv
~~~

## 结论、回退与清理

[预读加回收版的整组结果](../../../evaluation/test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md)相对 D 峰值低 19.86%，墙钟相差 0.17%，内存时间积低 12.59%。两个目标在这一次 C4 BPO 中同时达到。两次保存合计仍多用 0.80 秒。保留显式回收版供后续实验，频繁复用未封层数据时需先验证重读成本。可显式选择预读版隔离回收影响，使用原 clear 安装回退到当时的默认。两轮均保留，未把单次观测推断为跨任务收益。

完成统一入口、rollout、C4、构建、清除隔离、回放约束、目录和数据复算。未重采、重跑正式组、执行 Maven 或历史全量回归。两轮样例和两次独立计时均核验服务、父退出、快照、挂载、进程、句柄、映射与资源释放。已检查链接归属，释放制备和运行层，移除中间编译树、一次性导出与临时 ACL，停止本批本地镜像服务。最终安装位于忽略目录，精简私有事件和复算输入在仓外。

## 末波运行时报告空闲小块

2026-12-30 · 工程批 07g2TuuI · [内核补丁](../../../idaxfs/linux/idax/standard-kvm/live-report.patch) · [构建器](../../../evaluation/setup/live_report_build.py) · [四路计时与取舍](../../../evaluation/test1-e2e/c4/batches/pHyXVrZU/ACCEPTANCE.md)

[保存时报告版](../../../evaluation/test1-e2e/c4/batches/xAnwZB8T/ACCEPTANCE.md)超过关闭普通预读版峰值的采样集中在末尾。当时匿名内存的差距大于文件内存的差距。要检验的是，最后一次保存之后，分支已经归还给客体伙伴系统的内存能否更早还给宿主。预先以整图峰值 ≤ 8.098 GiB、耗时 ≤ 178.78 秒为目标，要求内容、隔离和反馈全通过。保留原生自动预读，不做读后回收。

构建 `a8aef43803b80cfb07cbb440c14a73cc83b9b7415f0829198aaa919e25b120ec` 从 `2b89624a` 派生。只在 indexed 且清除关闭时报告小块。第一次保存完成后，原有 order 6 及以上释放通知触发的后台任务也遍历设备允许的低阶空闲块。通知合并延迟从 2 秒缩至 0.5 秒。低阶后台遍历用约四分之一链表的批预算，保留原有取整与批尾处理，保存与高阶仍用原十六分之一预算。没有独立轮询、附加等待或文件缓存扫描。仅释放小块且没有既有通知时不保证及时报告。频繁分配同一批页可能增加重新缺页和报告开销。

冷启动和各路终验沿用已有状态读取。每轮工作开始时固定计数归属，保存报告进入 `checkpoint_small_pages`，后台报告进入 `live_small_pages`。两者都含重复，后者还会继承公共前缀，不能跨分支相加推算节省量。宿主收益看独立批的 cgroup 实测。

**三组双 VM 样例各一次，均通过。** [整页](live-pages.csv)的 23,056 个位置含一个空洞，23,055 个有来源的页均同帧，源文件普通页零插入。六个复制目标合计 1,536 页，四个实际改写各新增一页。[尾页](live-tails.csv)三种读法均零插入，只有左侧写者新增三页。[私有扫描](live-scan.csv)左右路各新增 2,048 页，均无读后移除。对照 t7kxNJMU 的原回执，样例只检验机制和回退，性能以单独整图计时为准。

令 `E`、`V` 分别指向 t7kxNJMU 和 07g2TuuI 的仓外目录。新建时按上一节替换批目录和内核选项为 `--standard-live-report`，其余输入与运行命令相同。复算时执行下列命令。

~~~bash
evaluation/run.sh dax-readahead-report "$E/guest/reads/tails" "$V/guest/reads/tails" --tails | awk -F, 'NR==1 || $1=="standard-kvm-live-report"' | cmp - improvements/dax-readahead/results/live-tails.csv
evaluation/run.sh dax-readahead-report "$E/guest/reads/scan" "$V/guest/reads/scan" | awk -F, 'NR==1 || $1=="standard-kvm-live-report"' | cmp - improvements/dax-readahead/results/live-scan.csv
evaluation/run.sh shared-reads-report "$E/guest/reads/expanded" "$V/guest/reads/expanded" | awk -F, 'NR==1 || $1=="standard-kvm-live-report"' | cmp - improvements/dax-readahead/results/live-pages.csv
~~~

核对服务正常退出、挂载、文件句柄、设备与硬链接归属后，已清理样例运行层、制备、编译临时树和 ACL。保留忽略目录中的安装件和仓外精简回执。

## 默认配置与回退

2026-12-30 · 机制批 0vryKv0s · [构建器](../../../evaluation/setup/batched_report_build.py) · [间隔补丁](../../../idaxfs/linux/idax/standard-kvm/batched-report.patch) · [C4 工程批 kVXvC4gp](../../../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)

**默认选择 `standard-kvm-batched-report`，构建 `946901b455de050e98399fcf587c08146027c2a4ce3b2cdca3e46f7345d26930`。** 保留共享读取、共享尾页、Linux 自动预读、保存和运行时报告小块。相对上一节只恢复 2 秒通知合并延迟。仅当设备收到原有释放通知或仍有未完工作时安排后台报告。无新计时器、清缓存或读后回收。

目标是同时达到原 D 的时延和关闭普通预读版的峰值。2 秒版单次 174.36 秒、8.056 GiB、并发均值 6.185 GiB，比 D 快 4.42 秒、峰值低 11.23%。相对原生自动预读对照少 8.95 秒、193 MiB 峰值。首路至末路完成时的匿名均值比仅保存时报告版少 611 MiB。该窗口仍出现全局峰值，容量余量只有 43 MiB。保存与首反馈均值仍高于 D，跨图和重复测量尚未验证。

- 内存优先可显式选择 `--standard-live-report`，单次 7.683 GiB、180.27 秒。时延优先的 `--standard-free-report` 为 8.329 GiB、169.23 秒。三者保留相同文件缓存策略。显式版本都配合 `--guest 1x4096`、`buffered --guest-expedited`、`C --handoff indexed`。历史正式三组继续用 `--standard-clear`，原通用构建可显式指定 `--opt19-next`。
- [整页](batched-pages.csv)与[尾页](batched-tails.csv)去掉内核名称后和 0.5 秒版相同。23,055 个有来源页均同帧，普通源页零插入，目标和写者独立。[私有扫描](batched-scan.csv)左右各 2,048 页，均未主动移除。复算沿用上一节三行命令，依次将对照目录改为 07g2TuuI、候选目录改为 0vryKv0s、`live` 改为 `batched`。
- 统一入口、rollout、C4、默认与显式目标、清除隔离、终验窗口和目录测试通过。解析实际默认安装与 indexed 参数，核对与计时种子的配置和摘要。重算两版六张样例表以及 xYcqxhTg、gOuhHhid、xAnwZB8T、pHyXVrZU、kVXvC4gp 五组公开表，逐字节一致。没有重跑旧正式图、顺序读回收或历史全量回归。本次只验证运行时空闲页报告，分散写入之间的自动预读限制仍见[早期分析](ANALYSIS.md)。
- 释放运行、制备、临时编译树和 ACL，关闭本批镜像服务。保留安装件与仓外复算输入。后续若分支高频重用、频繁保存或内存上限接近 8 GiB，先测报告批量与重新缺页成本，再决定是否缩短间隔。
