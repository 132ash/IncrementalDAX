# 文件对照的测量边界与复算

2026-12-19 · [验收与反例](ACCEPTANCE.md) · [原计划](../PLAN.md) · [新批次命令](../../../evaluation/file_io/README.md)

## 原回执复算

在仓库根运行。第一组仅使用公开 CSV 验图。第二组需要实验机保留的私有目录、GCC、静态 libcrypto、NumPy 和 zstd。复算不启动 VM、访问模型或重放请求。覆盖集校验在独立临时目录重新生成一个 512 MiB 文件，用完自动释放。图使用系统 Python、Matplotlib 及 Noto Sans CJK JP，换渲染器或字体可能改变 PNG 的字节。

~~~bash
set -euo pipefail
stage=improvements/shale-comparison/results
cmd=improvements.shale-comparison.scripts
out=$(mktemp -d /data/idax-file-report-XXXXXXXX)
export MPLCONFIGDIR="$out/mpl"
/usr/bin/python3 -B -m "$cmd.plots" "$stage" "$out/fig"
for f in "$out"/fig/*.png; do git show "9838113c:$stage/${f##*/}" | cmp "$f" -; done
~~~

~~~bash
batch=/data/idax-shale-comparison-20261219-lapBlEhP/base
history=/data/idax-branches-9nVjO6s0
mkdir "$out/csv"
sudo -n /usr/bin/python3 -EBu -m "$cmd.results" "$batch" "$out/csv"
sudo -n /usr/bin/python3 -EBu -m "$cmd.real" "$history" "$out/csv/real.csv"
for f in "$stage"/*.csv; do cmp "$f" "$out/csv/$(basename "$f")"; done
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/shale-comparison/tests
rm -r -- "$out/fig" "$out/mpl" "$out/csv"
rmdir "$out"
~~~

本批目录只保留核验材料，不能复用为新实验目录。其父目录已恢复 0700。`files/` 内有图、按分支附摘要的事件流、冻结布局、实际动作、三轮稳定 PFN 汇总与 RAM 校验。`pmem/pm2` 保存 12 项成功结果、原串口与内核输入摘要，`pm1` 保留故障记录。`receipts/` 按准备批次保存冷启动配置、FLUSH 和清理结果。`capacity-*` 只需 OCI 清单、配置和转制摘要。原型复用 `/data/idax-vr-prototype-xu4pEIIu/prototype.json`，SHA-256 为 `51f42093cd0e6039d4ecb51544b72ec7bd72717469bd62cce23214d83e3c4e10`。

[阶段复算](../scripts/results.py)逐项复核图摘要、真实构建、事件字节数与摘要、继承游标、冻结标记、开关、父退出、RAM 与服务清理，跳过的 IDAX 失败必须尚未进入 rollout 且已清理。每个有效组只计一次。重新解析 pmem 串口，与保存的解析结果对照。`pairs.csv` 记录 10 个未执行的预定位置，空单元格表示缺测。新批次可重新执行同一场景，图含代码版本、容量镜像关联和本地临时服务标识，不能要求跨新批次的图或耗时逐字节一致。本批在扩展场景时增加了布局记录，早期 `gate1` 只留 extent 与根证据，没有逐文件来源表，主样例有完整来源核账。

## 配置与输入身份

- 同机 Intel Xeon Platinum 8562Y+，宿主 `6.19.9-idax-asb-host`，数据盘 ext4。NUMA 0，C/M/S 限制在 CPU 16 至 30 的偶数核，独立 QEMU 用 32 至 46 的偶数核。每 VM 2 vCPU、8 GiB，IDAX 整组和每次 QEMU 各限 30.5 GiB，禁交换。IDAX 有效配置 KSM 关闭，QEMU 禁合并。CPU 集、内核、VMM、模板与缓存条件有差异，未组成跨系统时间对。
- C/M/S 为 `opt19-next/integrated`，构建 ID `6be21be02761d51647922d98189edeb54bbcd128daf6fc9b3e8ff2c68e40951e`。Firecracker 1.15.1-patch-v1，guest `6.19.9-idax-asb-guest` 的 SHA-256 为 `eeb2938038c7b449b602d89b4ac4ccdd39ac75b4a5bbf0dd71454c53a4a42367`。主样例 Django 镜像摘要 `sha256:63e2e4d9ac42c73b2504606f895d6030d735885e9c0bacc8a2add11c86166771`。工作设备 64 GiB，容量组单独制备。[各组摘要及成本](trials.csv)列出所有图、镜像、回执、动作和 RAM 核验摘要。
- 启用 Hybrid、原位封存、默认自动压实和懒注册。实际操作期 `full_overwrite=Y`、`handoff_mode=0`、`discard_handoff=N`、`compact_windows=N`、`dirty_gaps=N`、`count_writes=Y`。仅 `warmN` 及其继承者为 N。核对每个保存根的交接与增量开关。自然 guest 缓存、DAMON 开启，额外回收关闭，合成图不插入等待，准备缓存核验后每组初始宿主后备驻留为 0 B。模板制作对本批目标单独 fsync 和 DONTNEED，未全局清缓存。
- IDAX 使用普通 ext4 缓冲写，冻结标记为 4 KiB、delalloc 和 dioread_nolock 开启、无 ext4 日志。VMM 为 Writeback，正文后备走直接 I/O。七次准备审计都记录两次 FLUSH 增量和 `upper.data`、`upper.index` 同步。只验证应用同步后同机恢复、独立 RAM 校验和旧根保留，未做掉电、异机恢复或断电原子性验证。
- 标准 pmem 采用 QEMU 8.2.2、q35、KVM，以上同名 host 内核作为 guest 启动，SHA-256 为 `9983dfc69e6d0cc6dc041f3fd0c6119cd1fe45b1cb1d3b8232c64b627255d342`。只读文件后备 `share=on,readonly=on`，ext4 `ro,noload,dax=always`。小改另配 2 GiB virtio-blk，`cache=none`，独立 ext4 上层。`metacopy=off`，下层密集且无未初始化 extent。独立新建镜像未与 IDAX 配平缓存。串口保留 mountinfo、设备 DAX 位、容量、注册探点、计数及丢失检查。
- [生成器](../../../evaluation/file_io/fixture.c)源码 SHA-256 为 `794d0411a28b9d82638f5a14a54f632e17317871d58641973ad2f893dffb24d0`，静态二进制为 `7d3a2c14d84cc6ba8bea5b6959e3bb1c5e2e38f82c3fd1774a68107785c06d5b`。页内容由固定种子、版本及字偏移生成，写入缓冲在模板内生成并只读映射。主样例和对照使用相同版本 1 字节，同层第二遍换版本 2。[参考值](../../../evaluation/file_io/guest.py)用宿主字节切片独立应用修改。`file_rq.ko` 为 `14690c3afd86c73e73c6d0da3eb9229987dc285563ec0d6b3bec0798d3013876`。

## 文件、块和版本

[最小门槛](gate.csv)中的 `expected_digest` 和[读者表](readers.csv)中的 `sha256` 是对三段摘要的十六进制串按序拼接再取 SHA-256。主样例图为 `12f31b0ce02d59e6e1889c13c7db5a2d41e6ee39b9bee592d4f5fd996ad83bb9`。初始根和两个后继分别比对了以下全量分段 SHA-256。

| 范围 | SHA-256 |
| --- | --- |
| 首 128 MiB | `a653239ff78f98cb70dd19ad25af9774d1604a6f863f077553fdb17091c6ba18` |
| 原中间 256 MiB | `b1a767ed3863d35504ffb80c6f21e30a24efb738558069bcda3d995a15d183f7` |
| 新中间 256 MiB | `247e1e43c559d2b08d8351f121cf00686f606bd6d02b83506a356418a9c18507` |
| 末 128 MiB | `fb833a656f471617abc9e3bc8ff083bd93318e5839efe0f7c74a1357c42eb8a2` |

[布局解析](../../../evaluation/file_io/layout.py)在父退出后、实际派生前读取该根的只读元数据。先按 inode 与代次定位 ext4 完整 extent，再检查每页 8 个扇区的实际来源与连续性。主样例初始全在封存的第 1 个增量槽。改写后由写者原私有上层发布到第 2 个增量槽，根从 2 变为 3。绑定编号从 2 变为 4，两者绑定代次均为 1。根代次和绑定代次分开核验。[来源表](sources.csv)的 `same_source` 同时要求宿主文件身份、偏移、绑定、代次和 guest 来源位置相同，`published` 要求等于本次封存的上层身份。新文件和填洞没有旧来源可对齐，保留空值。

读者的 `left/right` 来自各自 `pread` 窗口内的实际 DAX 需求。`shared` 还要求[三轮同时驻留](../../../evaluation/checkpoint/lifecycle.py)的宿主只读映射逐页稳定且相等。单读者的配对栏留空。`removed_before` 计从继承的冻结游标到首次读前该 inode 与代次的普通页移除，`added_in_read` 只计首次读窗口新增的普通页。安装数覆盖整个根，不能作为目标需求数。首个有效字节只定位到首次 1 MiB `pread` 返回，主样例左右各为 8.785、9.507 ms。前、中、后读取和增量哈希分别用时约 332.7、536.5、260.4 ms 与 333.8、536.6、260.3 ms。

[请求表](requests.csv)按应用操作分窗，`W` 核对成功返回的偏移和长度，`w` 核对 `write_end`，`b` 为 ext4 组 bio 前的页。按相同文件页位置对齐发布根设备块和成功完成的请求。写端数量包括发出、重排、成功与零长完成，分布为字节数乘次数。只把成功且有载荷的完成量计入正文。读取、FLUSH、发出时的 FUA 和 PREFLUSH 分列。目标文件外的写合并列 `other_write_B`，不猜测目录、位图或其他文件的分摊。主样例无日志块，分层索引写另列。

| 写入情形 | 应用调用 | 改变来源页数 | 目标旧块读页数 | 非空写完成数，整设备 | 应用同步写 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 主样例 1 MiB | 256 | 65,536 | 0 | 2,542 | 949.709 |
| 4 KiB 顺序 | 65,536 | 65,536 | 0 | 1,686 | 1,011.371 |
| 256 KiB 顺序 | 1,024 | 65,536 | 0 | 1,968 | 939.860 |
| 1 MiB 起点后移 1 B | 256 | 65,537 | 4,353 | 1,640 | 3,033.370 |
| 256 MiB 新文件 | 256 | 65,536 | 0 | 2,162 | 911.904 |
| 同一私有层两遍合计 | 512 | 65,536 | 0 | 3,814 | 1,624.027 |
| 已分配零正文 | 256 | 65,536 | 0 | 222 | 990.630 |
| 4 KiB 随机排列 | 65,536 | 65,536 | 0 | 65,537 | 2,011.589 |
| 先读后改 Y | 256 | 65,536 | 0 | 1,047 | 959.997 |
| 先读后改 N | 256 | 65,536 | 0 | 2,013 | 1,022.334 |

- 主样例发出 3,071 次共 275,472,384 B，重排 529 次共 7,032,832 B。完成 2,543 次含一次零长，载荷 268,439,552 B，余额 0。独立 FLUSH 发出与完成各 1，FUA 和 PREFLUSH 为 0。归一化到每 GiB 覆盖，目标写 1 GiB，整设备多 16 KiB。写调用期进程有 4,097 次次缺页、0 次主缺页，即每 GiB 16,388 次次缺页，包含输入映射，不能解释为目标页写故障。未采 VM exit。
- 错开 1 B 时观察到 61,184 次 4,096 B、4,352 次 4,095 B 和 4,352 次 1 B 的 `write_end`。文件块读 17,829,888 B，不能只按整个范围首尾两页估算。未将所有块读都认定为不可避免的复制。
- 同层重写两遍间没有封层。两遍目标各写 256 MiB，第二遍应用耗时 692.234 ms。`chains.csv` 对该行的 `app_ns` 取末遍，`sum_app_ns` 为两遍合计，宿主整链从第一遍起算。
- 原始主样例和两种先读后改的 guest 共享旧页复制量除以成功写入量依次为 0、0、1。两种先读后改都核实了预读全文件的实际 DAX 需求。计数包含分支内所有文件。块读、共享页复制、应用传输、实际宿主物理 I/O 不相加。

## 同步、保存与整组资源

[链路表](chains.csv)中应用开、写、同步、关来自 guest 单调时钟。主样例分别为 0.011、793.599、156.073、0.017 ms。应用总时间包含系统调用间的少量统计工作。宿主从写者请求发出计起，把保存绝对时刻减去 rollout 起点，再与分支时间相减。没有跨时钟求差。

| 主样例边界或成本 | 实际观测 |
| --- | ---: |
| 整组启动至模板快照结束，模板 RAM 层 | 6.022 s，1,145,344,000 B |
| 写者派生，应用请求至保存开始 | 151.219 ms，1,043.804 ms |
| 保存，冻结，交接 | 855.596 ms，44.812 ms，115.248 ms |
| 冻结阶段写，安装增量页 | 32,768 B，65,538 页 |
| 封层文件长度，索引写入，压实搬运 | 268,500,992 B，3,317,760 B，0 B |
| RAM 脏字节，丢弃统计，新增 RAM 层 | 339,951,616 B，256,638,976 B，329,715,712 B |
| 暂停，RAM 导出，RAM 同步，发布 | 0.501 ms，193.794 ms，38.329 ms，328.864 ms |
| 父退出后两路派生的并发跨度 | 226.111 ms |
| 宿主请求至两个后继返回摘要 | 5,165.466 ms |
| 两根释放耗时合计，整组历时 | 74.463 ms，17.738 s |
| 整组峰值，积分，CPU | 2,526,711,808 B，27.086 GiB·s，12.261 CPU 秒 |
| 整组宿主读和写 | 1,913,480,192 B，2,286,319,104 B |

子阶段有嵌套，不能加总。整组含初始文件准备、旧根重读、隔离检查和最后释放，按 0.25 GiB 归一化为 49.044 CPU 秒/GiB。未隔离纯写者 CPU、所有后台排空、页表和 KVM 元数据或所有后备按物理页去重后的保留量。封层长度和 RAM 层大小均不能解释为净实占。`both_return_ns` 是两个成功摘要返回时刻的最大值，早于宿主完成最后一次摘要比较。没有把诊断近似边界写入[正式配对表](pairs.csv)。

## 次要场景

[填洞表](holes.csv)保存分配返回次数与长度，单位为块。`2048x2` 表示每次 2,048 个 4 KiB 块。初始孔洞没有 extent，映射填洞和 pwrite 填洞都在 IO_SUBMIT 时分配 2 次，共 4,096 页待转换，冻结后均有一个完整有效 extent。两种映射各有 4,096 个文件故障与写故障，成功的 `msync / fsync` 依次为填洞 29.368 / 0.439 ms、密集覆盖 39.275 / 0.779 ms。pwrite 填洞的末次同步为 57.981 ms。三组应用总计分别为 107.125、297.551、131.409 ms，保存约 385.604、378.470、399.277 ms。guest 无 THP 接口，文件故障以 4 KiB 观察。无法在相同构建上另测默认大页策略，也未获取分配调用逐次等待。

[小改表](copy.csv)的 C 旧读只计目标文件块，私有正文按改变宿主来源的页计，独立额外块写见请求表。64 B 局部改的旧读量为有效字节的 64 倍。OverlayFS 的旧读取 `dax_iomap_rw` 成功返回值，复制取 `do_splice_direct` 成功返回值，两层观察同一批字节。切点分配为 `st_blocks × 512`，打开前均为 0。仅打开组没有写和 fsync，后两栏是相应位置的再次取样。每次都在计量窗外核对 lower、upper、merged 全量内容。[区间表](ranges.csv)按页列探测，整次窗口的 `window_file_read_B` 在五行重复，不累加。

[页描述符](memmap.csv)中 C 从 `IDAX_MEMMAP_STATS` 读回容量、注册页、描述符大小与累计时间。`before_B` 为分支操作前，`descriptor_B` 为读后，`after_B` 为分支退出前。初始模板这三个时点在启动后、读取后、保存后。2、8、32 GiB 的读后注册页为 46,080、45,056、45,056，累计注册时间 3.375、3.435、3.185 ms。各根占四个绑定，余 1,020 槽。扣除顶部预留后，最高绑定以上分别余约 62.787、62.777、62.752 GiB。没有绑定失败，支持该布局不能推出任意大文件都能绑定。

[标准 pmem 表](pmem.csv)核对 `devm_memremap_pages`、区域与设备长度、DAX 属性及实际成功字节。按实验机相同内核 BTF 的 `sizeof(struct page)=64` 乘注册页数。该列为推算，注册时长留空。设备注册前、后、挂载和读后仅取 `MemAvailable` 快照，不能替代直接测量元数据。QEMU 的峰值从启动至退出，含正确性核验，未计离线造盘。

[覆盖表](coverage.csv)在映射存活时记录注册页变化，按真实后备 2 MiB 边界选页。`faulted` 是实际访问页中也有映射故障 DAX 事件的页数，映射可批量建立，不能用故障数代替应用触达页数。重新构造文件并逐段复核访问顺序及 SHA-256。没有记录所有时刻的独立注册峰值，未测早于 IDAX 挂载的描述符或子代退出后独立私有内存。

## 真实图的适用条件

[复算程序](../scripts/real.py)顺序读[四个原回执包](../../post-fork-sharing/results/BRANCHES.md#如何复核原回执)。按[保存的路径摘要](../../post-fork-sharing/results/branches/streams.csv)核对每路元数据、事件数、摘要、应用字节和失败窗口。沿用[原图结果](../../post-fork-sharing/results/branches/receipts.csv)的等待、命令、反馈与退出码，共 309 次工具调用、69 项评分。50 项终验中 42 项通过、8 项失败。没有重新采样或省略失败路径。

[逐图统计](real.csv)只计应用动作内工作盘普通文件的成功 `W`。连续段限定在同一分支、动作、inode 和代次内，同一文件下一次写必须紧接前一次结束。操作切换、非连续写、新建、截断、释放或预分配会切断连续性。新建或截零后归入对应类别，其他旧值未知。`forward_gaps` 只计从已知长度向前跳写的次数，无法还原每次跳写对应的真实 ext4 洞。`pruned` 按原路径的 `prune` 决定计，未保存的终验路径不自动计为剪枝。

| 图 | 保存 / 路径 | 明确剪枝 | 最长连续写 B | 来源未知总 B / 最长段 B | 跳写次数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Django PATR | 7 / 13 | 2 | 851,719 | 0 / 0 | 0 |
| Django TVCache | 2 / 22 | 0 | 851,719 | 0 / 0 | 0 |
| Ruff BPO | 4 / 17 | 0 | 117,484,602 | 2,012 / 295 | 3,319 |
| Ruff PATR 长图 | 8 / 19 | 6 | 117,488,307 | 664 / 233 | 3,281 |

[短片段成功整页写](../../file-lifecycle/results/writes.csv)中 Django 1,251 页次、Ruff 563,103 页次均归于新建或截零后的逻辑零。Ruff [另一份按存活页版本的核账](../../version-reclamation/results/WRITES.md)共 234,167 页，父代块有正文的 42,635 页全部对应新文件。父代块有正文无法证明文件继承旧值。Django [双后继](../../file-lifecycle/results/sharing.csv)直接共享 976 + 25 个完整页，332 个双读尾页没有物理配对。其余图缺少对应长覆盖的双后继物理交集。

[未保存分支](../../history-reuse/results/FOLLOWUP.md)中 Ruff PATR 四路首次提交 1,137,420 页次，严格匹配 593,544 次，工具结束前 49,559 次。Ruff BPO 八路分别为 2,448,332、371,198、138,862。Django TVCache 二十路为 5,211、449、433，PATR 四路无首次提交。这些是内容或块侧观测，不能归为已发布的同文件改写。[评分重建](../../history-reuse/results/REBUILD.md)受 `unicode_names2` 缺失被监测目录影响，未将构建重做归因于存储。
