# Ruff 多代选择的复算方法

2026-12-18 · [计划](../PLAN.md) · [图与规模](graph.csv) · [执行器](../../../evaluation/workloads/runner/README.md)

## 固定输入与检查

[冻结图](../../../evaluation/workloads/graphs/ruff-patr-long.json)使用与 Ruff BPO 相同的 #7882、离线镜像、三项评分和独立终验。新图要求在工作树补回归用例。共享第一轮离线构建，之后以评分结果滚动选择。每条路径的选择、命令、返回码、预期输出摘要和等待已冻结。图内只保留回放需要的操作和元数据。

- 逻辑图摘要为 `f78afa5ed5f800f52d7995b3b061ecd7799807b54593e67ab35f6f637ea05476`，文件 SHA-256 为 `b98f2bfbd4eb18b4baae1b470acc08f74702f04480a32afd2c5c6ff7dad2476c`。
- 输入摘要为 `f602b1f77c1da330d1f05be7433740fd8e59423d0b6607755dc5ad15a1da81b1`。镜像与环境见 [ruff.input.json](../../../evaluation/workloads/graphs/ruff.input.json)。
- 采样只做一次，原始图摘要为 `f5cdec8ae11cae4038971da5800810dce75baaaadfcf748e6cee1eb35dec730d`。模型等待来自 49 条用量回执，累计 213.936 s，存在并行。采样器将等待写进图，回放时才有 WAIT 事件。采样时逐项核对请求等待，回放时核对包含 WAIT 在内的事件序列。

仓库根运行以下离线检查。旧 Ruff BPO 文件排名已退役。[历史检查](ACCEPTANCE.md)中的前 4 和前 8 名按父代已修改页数倒序、同分按文件序号。它不参与长图的扇区计算。[原复算输入](../../evidence/results/ACCEPTANCE.md#退役清单)单独保存。

~~~bash
evaluation/run.sh test
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation/workloads/tests improvements/file-lifecycle/tests
~~~

## 从私有诊断回执导出

有本次回执时只需设定私有批次绝对路径 `batch` 并运行下方命令。无回执时可按[运行指引](../../../evaluation/README.md#需要完整图时)重放已冻结的 `ruff-patr-long`，C 使用 `--trace-sources`。无需模型凭据。新批次的实际分配、后台 GC 时序和块地址可能不同，逐项重新核对。

~~~bash
graph="$PWD/evaluation/workloads/graphs/ruff-patr-long.json"
replay="$batch/replay/ruff-patr-long/C"
dest="$batch/recomputed-$(date +%Y%m%d-%H%M%S)-$$"
sudo -n /usr/bin/python3 -B -m improvements.file-lifecycle.scripts.analyze "$graph" "$replay" "$dest"
~~~

[导出程序](../scripts/analyze.py)核对输入、事件反馈、有效开关、DAX、发布顺序及释放回执。它只读 `result.json` 和 `source-trace/`，在新目录生成两张表。比较原表时使用同一批次。逐波和逐来源明细见 `9838113c:improvements/file-lifecycle/results/` 下的 `waves.csv` 与 `bodies.csv`。原始诊断文件仅限本机私有归档。禁止将诊断时间直接配入正式性能对照。

## 每波统计

1. [采集](../../../evaluation/workloads/runner/source_trace.py)发生在全部 VM 退出后、释放旧句柄前和释放后。仅复制已绑定的只读索引节点，按已发布的路径核对设备、inode、代次、长度与分配量。正文只取文件属性。首槽基底、索引、RAM、未保存工作层及非发布路径不进增量正文分母。
2. [解码](../../../evaluation/workloads/runner/source_ranges.py)按 [IDAXBLK1](../../../docs/design/03-core-mechanisms.md) 遍历所有叶子，校验节点头、代次、边界、每槽扇区和节点总数。对同一设备、inode、代次和 512 B 后备偏移在各保留根间去重。洞与 ZERO 均不引用正文。
3. `waves.csv` 每行是一个完整波次，0 为开场。`next_barrier_ns` 是本波释放后到下一波释放前的观测间隔，单位为 ns。其余非计数列单位为 B。`pre_allocated`、`allocated` 是释放前、后保留根集合对应的 `st_blocks × 512`。`live` 取释放后各根索引并集，`shared` 只计至少两个根同时引用的相同偏移，每个偏移只计一次。这里不测宿主 PFN。
4. `stranded` 只统计仍有活跃引用的正文文件内，曾被某个已发布根索引、到本波结束已无保留根引用的扇区。按时点报告，不跨波累加。未曾被索引的空间、文件头、尾部索引及空洞都不以文件长度差推算。`initial_stranded` 只取开场来源。`full_dead_pages_bytes` 要求一个对齐 4 KiB 页的 8 个扇区均满足条件。
5. `mixed_live` 是这些混有失效扇区的来源内仍被引用的正文并集。`mixed_read` 按每个触及的 4 KiB 页仅读一次，估算若搬出全部存活正文所需的读取量。实际压实次数和复制量见 `compactions`、`copied`。`bodies.csv` 保留逐来源的首次出现波次、占用和扇区分项，不输出地址。
6. `exited` 是整份退出所有保留根的来源在释放前的分配量。`still_linked`、`next_linked` 分别核对当波、下一波结束时仍可从本批已发布快照链接观察到的分配量。末波无下一观察点。发布路径消失不能排除其他链接、打开文件、映射和未排空的租约，不能当作宿主磁盘净释放量。
7. `tool_writes`、`score_writes`、`terminal_writes` 分别取命令前后同一块设备写扇区计数的变化，终验包含补丁摘要。异步写回可能跨命令。`saved_path_writes` 只计最后有保存的分支动作窗口。这些计数不等于封层留存量，后者另由索引核实。

## 离线块分组对照

每个新增来源首次发布时，按当时可见的 guest 块地址递增遍历有效扇区。依照累计扇区数的二等分或四等分，在下一个 4 KiB 逻辑页边界切组。固定原分组，后继仅更新保留根引用并集。任一根按分组数估算的正文槽位连同基底达到 24 后，停止报告该分组及其后续估计。全部增量来源使用相同规则。

在原本仍混有存活正文的来源内，`lba2_exit` 和 `lba4_exit` 是分组后可整组退出的已索引字节。已整份退出的原来源不重复计算。`lba2_read` 和 `lba4_read` 是假设对剩余混合组搬出全部存活页时的估算读取量。保持本次根和映射不变，未模拟重新布局对写回、索引、绑定、压实选择和分配开销的反馈。该对照只检验粗粒度块地址分组，不能证明文件分组已有效。

## 第二阶段的输入和复算

短片段首次在同一批次关联文件、写回、冻结位图和索引。Django 完成，Ruff 首次诊断在恢复时未能验证继承的冻结标记。Ruff 重试使用独立批次。长图另开一次只读文件布局诊断，以核实有中间释放时的分组机会。四次运行均使用 opt19-next 的 C、原图反馈与录制等待。旧表继续指向首轮批次。

在原测量机执行下列命令。新批次按[运行指引](../../../evaluation/README.md#文件生命周期)分别生成。每个导出目录须不存在。程序校验反馈、父退出、实际构建与开关、RAM 核验回执、DAX 来源、分支事件流或冻结索引，生成的表不含文件、页帧或设备地址。

~~~bash
set -euo pipefail
django=/data/idax-life-edges-20261218-024830-2929349
ruff=/data/idax-life-retry-20261218-025428-2962942
layout=/data/idax-life-layout-20261218-030019-2976638
out=$(mktemp -d /data/idax-recompute.XXXXXXXX)
sudo -n /usr/bin/python3 -B -m improvements.file-lifecycle.scripts.edges "$django" "$ruff" "$out/edges"
sudo -n /usr/bin/python3 -B -m improvements.file-lifecycle.scripts.layout "$layout" "$out/layout"
test "$(find "$out" -name '*.csv' | wc -l)" -eq 11
for f in "$out"/*/*.csv; do
    case "${f##*/}" in
        lifetime.csv|truncate.csv|footprint.csv)
            git show "9838113c:improvements/file-lifecycle/results/${f##*/}" | cmp "$f" - ;;
        *) cmp "$f" "improvements/file-lifecycle/results/${f##*/}" ;;
    esac
done
sudo -n rm -- "$out"/edges/{devices,edges,lifetime,sharing,temporary,truncate,writes}.csv
sudo -n rm -- "$out"/layout/{footprint,groups,layout_run,unions}.csv
sudo -n rmdir -- "$out/edges" "$out/layout"
rmdir -- "$out"
~~~

### 短片段

- [edges.csv](edges.csv) 是保留的两份成功诊断，含图、构建、结果与索引清单摘要以及整段开销。Ruff 的两次保存后另有仅检查恢复的 audit 分支，未执行整图终验。`--trace-layout` 为整图专用。短片段通过 [lifecycle](../../../evaluation/checkpoint/lifecycle.py) 同时采集事件和冻结元数据。
- [devices.csv](devices.csv) 每台 VM 一行。按实际根设备和 `diskseq` 核验两端的 DISCARD 限制、次数和扇区差。限制单位 B。摘除和复制计数为该分支起止间的 guest 累计差，含诊断操作，不能直接归因到单个应用文件。子代从继承的冻结标记后读取，验证环容量、摘要、动作游标和漏事件计数。
- `lifetime.csv` 的写次数和字节仅计原动作窗口内成功的 W，另按 w 逐页核对实际写入范围。live_pages 为冻结时仍有效的修改页，mapped 匹配同代 inode 的有效 extent 和已分配位，confirmed 还要求 b 后有整页请求成功完成、块号一致且指向本次封层的增量正文。以保存回执的 previous_upper.data 核对该来源及其代次，临时文件也执行同一检查。block_write_bytes 是根盘自观察起到冻结的写完成量，包含元数据及继承的解冻活动。writeback_bytes 是宿主冻结前后写计数的差。
- [writes.csv](writes.csv) 以成功 write_end 按整页或局部写拆分。origin 取本分支最近的新建或截零。logical_zero 表示本次新建或截零后页的首次写入，same_epoch 表示此后又触及该页。replacement 只说明这一文件代次后来或此前完成过目标已存在的重命名，未还原被替换的 inode。
- [temporary.csv](temporary.csv) 只计本代新建、成功写入且随后释放的文件。按失效前页版本记录覆盖字节并集。同一文件可出现在多个类别中，文件分母见 lifetime。no_submit_observed 表示没有该页提交证据。匹配分配、提交、发出、重新排队与成功完成后，另有更新分配或写完成时记为 reallocated_or_rewritten。位图空闲且仍有完整增量映射才记为 free_indexed。顺序不明、重复提交或无法确认时记 unknown。
- `truncate.csv` 仅追踪父代有效修改页。retained 要求子根仍指向同设备、inode、来源代次和偏移。parent_only 表示该子根已换来源。free 和 allocated 取子根同一 ext4 块在冻结时的分配位。所有终止都保留原父根，片段不计探索期间释放。
- [sharing.csv](sharing.csv) 按祖先和父代分别剔除已失效的文件版本。两路命令都命中的文件读取或缺页为分母。dax_both 要求两路实际 DAX 需求事件命中同一绑定、代次和偏移，排除预取。在双后继自然终验后、任何额外版本检查前交替读取三轮 VMM 的只读文件映射及 pagemap。只有同一来源位置三次均驻留且 PFN 不变才进入物理交集与并集。缺失含未映射、已驱逐和不稳定页，不能推断尾页的 RAM 份数。

### 布局和回收期限

[布局采集](../../../evaluation/checkpoint/lifecycle.py)在每波 VM 退出后读取保留根的 ext4 元数据，不执行额外 guest 命令。要求 4 KiB 块、无 bigalloc 或 meta_bg。以每组空闲计数校验位图，未初始化组列为未知。只遍历增量 inode 表页中位图已分配的普通文件，排除无链接、加密、内联与未初始化 extent。不能归属的块继续保留在块分母内。相同偏移还要逐扇区验证连续映射及 LBA 一致性。

- [layout_run.csv](layout_run.csv) 记录图、构建、运行与诊断开销。seal_ms 只取 SNAPSHOT 的封层时间，不重复计算 FORK 回执内的父根采集记录。未开启 count_writes 和逐页探针，旧值复制仅在短片段测。
- [unions.csv](unions.csv) 按释放后保留根求并集。indexed、shared 为引用与共引页数，mixed_dead 是已退出全部根且后备仍有引用的页数。file_dead 及 large_run_dead 分别要求首次发布时属于已识别文件、至少 32 MiB 的同一文件连续逻辑段。free_indexed 要求所有仍引用该页的根均标为空闲，free_ancestor 仅计更早波次发布的部分。retained_elsewhere 只计同来源仍有引用、部分根已放弃的页。两种失效口径互斥。退出量单位 B，下一观测点为下波释放后。每波均为存量。
- `footprint.csv` 在释放前后按设备和 inode 去重，分别列已发布过的增量正文、增量节点和托管 RAM 分配量，单位 B。范围是本批运行目录和服务 cgroup 内的文件、打开描述符与映射。outside_roots 包括仍保留的托管 RAM。仅有映射且未知大小的项、未覆盖的链接和观测中消失的文件另列。不追踪整机其他进程，不将 inode 消失或重用视为已确认的物理回收。
- [groups.csv](groups.csv) 用[同一份顺序记录](../scripts/grouping.py)估算。每个来源首次发布时最多划出三个 32 MiB 的组，余量一起保留，两个策略的分组数和容量相同。LBA 对照按连续块段长度倒序，同长按地址。文件策略按同代文件连续逻辑页数倒序，同长按 inode、代次和逻辑起点。每个足够长的段只取一个前缀，组数不足按剩余块地址顺序补齐。未知页也必须归组。
- whole_exit 是原本混存的后备内可整组退出的页，mixed_read 为搬出其他混合组全部存活正文的假设读取页数。逐根保留 24 槽门槛，并按正文容量模拟存活率低于 0.30 且失效量合计至少 32 MiB 的选择。auto_copy 和 auto_shared 为可能触发的复制页数及其中与其他根共享的页数。未模拟新文件头、索引体积和分配反馈。prior_auto 表示先前已有可能改变布局的触发，此后只描述固定映射。不同波次不得累加。
- extra_exit_bound 单独假设每个仍有引用的空闲页都收到合法、按序的释放通知。只有组内全部剩余引用都符合 free_indexed 时才计入整组首次发布的页数，排除已经整组退出的部分。任何根仍在使用或位图未知都不计。该假设不改变 whole_exit、压实决策或后续波次。min_live 取保留根中各增量正文的最小存活比例，max_nodes 和 max_slots 分别为单根的最大节点与正文槽数，均含基底。

## 回归检查

在原构建机的仓库根运行。两个 Rust 目标复用已有依赖构建目录。独立块测试需要 ublk，集成存储测试需要项目已生成的构建环境。

~~~bash
evaluation/run.sh test
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation/workloads/tests evaluation/checkpoint/tests improvements/file-lifecycle/tests improvements/page-cache-ownership/tests improvements/handoff/tests
source IDAX_sandbox/scripts/env.sh
CARGO_TARGET_DIR="$PWD/idaxfs/target" cargo test --offline --locked --release --manifest-path idaxfs/Cargo.toml --features ublk --bin idax-overlaybd native::tests
CARGO_TARGET_DIR="$PWD/IDAX_sandbox/build/integrated/native-tests" cargo test --offline --locked --release --manifest-path IDAX_sandbox/Cargo.toml --bin idax-native
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
~~~
