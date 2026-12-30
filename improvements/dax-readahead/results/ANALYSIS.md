# C4 开启预读后，多出的内存在哪里

2026-12-30 · [阶段验收](ACCEPTANCE.md) · 独立工程批 GVhnX3OW

**预读确实能把未修改的封存页读进普通缓存。复现条件是同一文件的两处分散写入。** C4 的 22 个父分片没有观察到这种写入。整图更明显的变化是本路新文件的读写、回收和重读，以及三路终验集中结束。无探针计时不能逐页拆出各原因占比。

## 先分清两种读取

旧版在 IDAX 挂载上跳过 Linux 普通预读，仍有 IDAX 按需读取和来源预测。新版同时做了两件事。

1. [预读窗口先解析封存来源](../../../idaxfs/linux/idax/standard-kvm/dax-readahead.patch)。已装共享项会被跳过，连续段可向宿主发准备提示。[原双分支样例](pages.csv)中两版都有 23,055 个同帧数据页，普通源页插入为零。
2. 重新允许普通预读。解析函数返回成功，只说明本次处理没有报错。对于还空着的页槽，后续 ext4 检查主要排除空洞，其余可分配普通页。这里混合了本路新写的内容，以及未能确认来源的偏移。此前把这一整类都说成“已确认私有”过于绝对。

[8 MiB 私有文件](scan.csv)用直接写创建，随后每次缓冲读 64 KiB。按 [guest 事件](../../../evaluation/checkpoint/probes/probe.c)对这个文件逐条应用普通页插入和移除，在每次成功读返回时统计尚未读到的页。两路各有 128 次返回。旧版最多领先 0 页，新版最多领先 48 页，即 192 KiB。读完两版都留下 2,048 页。开启顺序读回收后仍最多领先 48 页，但读完只留 19 页。**提前放进来的量、读完留存的量和整组物理峰值是三个不同指标。**

## 两处写入会影响中间的只读页

父 VM 在 ext4 上用直接写创建四个 1 MiB 文件后封存。两个子 VM 从同一保存点恢复。左路在第 0 页改一个字节，或在第 0、96 页各改一个字节。右路不写。写入、预读、最终通读校验分三个窗口采集，按文件号、代次和页偏移核对。显式预读只发出整文件 `POSIX_FADV_WILLNEED`，该窗口没有文件数据读请求。自动路径仅顺序读取开头 64 KiB。

| 左路改两页后的观测 | 旧版 | DAX 预读版 |
| --- | ---: | ---: |
| 写入时新增普通页 | 2 | 2 |
| 显式预读时新增未改页 | 0 | 95 |
| 显式预读后，通读校验再新增未改页 | 95 | 0 |
| 另一文件读开头 16 页时新增未改页 | 15 | 15 |
| 其中超出本次读请求的页 | 0 | 0 |
| 该文件通读校验再新增未改页 | 80 | 80 |

[完整表](gaps.csv)中，单处写与右路对照均无额外插入。两版内容及隔离校验通过。新版在显式预读时就把第 1 至 95 页共 **380 KiB** 放进普通缓存。若随后读完整文件，两版最终都会为这些偏移建普通页。自动路径的这次短读没有提前多建页。

两版都读回 `dirty_gaps=N`。[脏区间合并](../../../idaxfs/linux/idax/native_catalog.inc#L178)保守地覆盖最早和最晚写入之间的整个区间。[安装共享项时](../../../idaxfs/linux/idax/native_catalog.inc#L536)会跳过其中尚未装入的干净页。显式预读让这个既有问题提早暴露。顺序读后回收只能缩短普通页的留存，无法恢复这些页的来源判断。

## 回到同一条 C4 BPO

| 单轮整图 | 峰值 GiB | 并发均值 GiB | 耗时 s | 两次新增 RAM 层合计 MiB | 五路终验根盘读 MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [D](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/rollout/cost.csv) | 9.076 | 7.622 | 178.78 | 901.13 | 1,072.11 |
| [共享读取 I](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/rollout/cost.csv) | 8.098 | 6.871 | 288.59 | 751.30 | 4,487.92 |
| [DAX 预读 I](../../../evaluation/test1-e2e/c4/batches/n8FhoSpj/rollout/cost.csv) | 9.311 | 7.315 | 183.20 | 1,043.50 | 1,235.86 |
| [加顺序读回收 I](../../../evaluation/test1-e2e/c4/batches/p21vxrkR/rollout/cost.csv) | 7.273 | 6.343 | 178.47 | 685.47 | 1,158.77 |

**哪些数据有共享来源。** 复查 [ITKvs5XD 的原 I 诊断](../../../evaluation/test1-e2e/c4/batches/ITKvs5XD/ANALYSIS.md)，沿 T5 封存版本追踪全部 22 个分片。六个后继路径的操作窗口里都没有命中这组源文件的写入、写缺页、截断、释放或空间操作事件。每路[终验](../../../evaluation/workloads/tasks/c4/contract.py)都会重新压缩、解码并读取临时输出。每路 1,861.74 MiB 成功的 ext4 文件读里，有 1,081.00 MiB（58.06%）可追到本次终验新建并已写过的 9,920 个文件。即使还原出的字节和基础语料相同，临时文件也有自己的文件号和新写入的块。终验期间没有新的封存交接，IDAX 不能仅凭内容相同就用基础镜像的页替换它们。这组读流量不能换算成新版的普通页数或物理占用。

**峰值在哪里。** [旧版](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/rollout/phases.csv)和[预读版](../../../evaluation/test1-e2e/c4/batches/n8FhoSpj/rollout/phases.csv)的三路首工具重合段，整组均值从 7,084.98 降至 6,996.82 MiB。末波工具结束后至开始退出，均值却增加 509.54 MiB，其中宿主文件项增加 493.44 MiB，匿名项只增加 2.79 MiB。末波第一次恢复前的最后一个采样，文件项已从 1,932.96 增至 2,225.46 MiB，差 292.50 MiB，与两次新增 RAM 层合计差 292.20 MiB 接近。这些数存在重叠。

两次实际峰值差 **1,242.07 MiB**。[旧版](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/rollout/peaks.csv)和[新版](../../../evaluation/test1-e2e/c4/batches/n8FhoSpj/rollout/peaks.csv)峰值前样本相差匿名 582.67、文件 634.11、内核 15.33 MiB。三个复制分支当时距离各自终验结束，旧版还有 17.05 至 26.46 秒，新版只剩 0.86 至 2.09 秒。峰值对结束时间重合很敏感。宿主匿名项含 VM 内存，文件项含 RAM 快照和文件后备，无法直接换算成 guest 私有缓存。

**为什么旧版能低 10.78%。** 两版 [guest DAMON](../../../evaluation/workloads/runner/vm/damon.py) 均按时间回收冷页，最短冷却时间配置为 100 ms，跳过匿名页。各路径从冷启动到终验记录的累计回收量如下。共享前缀重复，不能横向加总。

| guest 累计回收 MiB | trunk2 | b0p0 | b0p1 | b1p0 | b1p1 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 共享读取 I | 5,336.68 | 2,987.23 | 2,918.36 | 4,453.48 | 5,519.93 |
| DAX 预读 I | 2,893.93 | 762.81 | 1,183.07 | 1,590.32 | 2,537.69 |

旧版慢了 105.39 秒，各路径回收更多，终验根盘读量约为新版 3.63 倍。结合顺序读回收对照，证据更支持旧版用额外回收和重读换取了部分低峰值，恢复批量读取后更多普通页同时留存。物理后备跨批重新制备，每版只有一轮，无法量化各项的因果占比。

## 复查与复现

原 C4 使用 `evaluation/run.sh e2e verify c4` 核验。各独立批在分段表中取 `shared`，成本表取 `trial/I`。按表中摘要核对仓外 `result.json` 与 `monitor/host-timeseries.jsonl`。取每个 VERIFY 的 `guest_capabilities.damon_delta_from_cold.bytes_reclaimed_regions` 除以 2²⁰，结束时间用 `end_ns` 换算秒后减峰值前样本时间。独立页诊断按[原回执摘要](../../../evaluation/test1-e2e/c4/batches/ITKvs5XD/rollout/receipts.csv)核对 I 的 observations、各路元数据与事件流。用[分片集合](../../../evaluation/test1-e2e/c4/scripts/sharing.py#L117)匹配后继操作，按 VERIFY 窗口重置文件表。N 建立文件，按成功 W 扩展从零开始的连续写入范围，T 裁剪，X、H、P 移除。对同一文件号与代次，只有完全落在已写范围的成功 R 才计入新文件重读。

新增样例使用[同一构建、镜像与探针](ACCEPTANCE.md#双分支结果)，独立双后继图 `5260707436bf982be04803bc366fdb8053ca77cf4659b1a7867f4643b135fcbc`。每台 1 vCPU、4 GiB，组限 12 GiB。令 `G` 为新的仓外私有目录，保持本地只读镜像服务运行至两版完成。参数 `--gaps` 只选择[样例](../tests/gaps.py)，不改变内核参数。

~~~bash
for pair in before:shared-reads new:dax-readahead; do
    batch="$G/${pair%:*}"
    sudo -n evaluation/run.sh init "$batch" --guest 1x4096 "--standard-${pair#*:}" buffered --guest-expedited
    evaluation/run.sh prepare "$batch" C django
    sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh dax-readahead "$batch" mixed --gaps
done
evaluation/run.sh dax-readahead-report "$G/before/reads/mixed" "$G/new/reads/mixed" --gaps
~~~

保留 GVhnX3OW 时只需执行最后一行，结果与 [gaps.csv](gaps.csv) 对照。首次启动前误停镜像服务，冷启动取清单失败，无样例命令派发。保留失败回执，恢复服务后换新标签执行，两版各一次。检查 6 项冒烟测试、C4 复算、两份旧样例表逐字节一致、新表复算、错图和反向构建拒绝。已核对服务、VM、快照、句柄、挂载、映射及硬链接，删除本批运行与制备层，停止镜像服务并撤销临时 ACL。保留仓外精简回执。

**取舍。** 保留诊断，不改变内核和默认开关。未重跑正式组、旧任务全量或新增性能计时。未改页零插入目标在分散写入下未达标。下一步应区分已确认私有和来源未判定的页，并验证已有 `dirty_gaps` 位图能否让中间干净页保持共享。对 C4 容量则优先看新写文件的驻留与快照导出。
