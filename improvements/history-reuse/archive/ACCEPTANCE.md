# 历史版本复用的离线验收

2026-12-19 · Codex · [执行计划](../PLAN.md) · [候选机制](../OPTIMIZATION.md) · [常规 C](../../STATUS.md)

**离线机会验证通过。保留 C，优先核算封层引用能否释放新后备，暂缓写前判等。** 主要机会是 Ruff 评分重新生成的构建物。整文件相等漏掉大部分重复，按文件排序在高召回设置下又几乎没有额外贡献。尚未验证任何一次按引用提交、少分配、少写、物理释放或加速。

## 决策依据

| 问题 | 证据 | 取舍 |
| --- | --- | --- |
| 截零后能否避免申请私有页 | [Django PATR 两次整写](#截断重写与缓存页)有 16/18 页同偏移相等。全部已先加页，含尾共 20 个页位都换了盘块。另一代重写父增量为 16/19 | 仅保留事后上界。首次分配前缺稳定字节与截断后的可见性证明 |
| 新文件能否靠父文件定位 | [Ruff 第 2、3 波四个子根](SEAL.md)的 741,462 页中，父文件任意位置匹配 282,828 页。同偏移最佳单文件覆盖 275,228 页，整文件覆盖 87,874 页 | 保留跨 LBA 的区间对照。先不扩展任意位移索引 |
| 文件信息有多大贡献 | [每 256 页一段](SEAL.md#文件顺序与盘块顺序的等预算比较)，1/16 采样、上限四份，文件序和块序召回 98.52% 和 98.54%。[变长文件](SEAL.md#用同样多的清单字节查盘块)在低预算下有优势，但换成 1,024 页块段后仅一根仍领先 | 保留低预算单清单作对照。不能把文件分组、分段长度和投票预算的共同效果全部归给文件顺序 |
| 是否值得逐页复核 | 1/64 单清单只需约 0.95 MiB 的父索引，却要核对新旧各 1,066.95 MiB。全部任意位置候选中仅 8,816 页有直接后继 DAX 需求证据 | 先证实际少留和冷读成本。现有证据不支持只凭后读规模引入在线合并 |
| 换任务或 rollout 是否还成立 | [另三图](SEAL.md#换工作负载或回执)中，Ruff BPO 首条保存边 41,368 页匹配，后两条都是 0。Django PATR 为 82/130，TVCache 为 0/1,001。[独立七轨迹](ROLLOUTS.md)的 Sphinx 晚分支有 204/213 页仅在非对齐处找到 | 区分保存边、被剪分支和重建源码。题目、轨迹和切点不同，不能据此排名调度策略 |

## 方法与对照

验收要求先按事件核清两次读后整写，再在同一分母上比较直接父根、受限选择器与同预算块方案。只查原图在该时点已发布的直接父根中、能从已观测 inode 表解析的普通文件。基底或更早版本须通过该父文件仍有效的映射才能入选。没有枚举整盘、空闲块、未发布兄弟或未来版本。不使用后继读和评分反馈选择当前候选。没有父文件清单的初始根保留输入，匹配列空白。

- [回执解码](../scripts/observations.py)复用[已验收解析器](../../post-fork-sharing/scripts/measure.py)。核对图、反馈、保存与释放、构建与开关、RAM 审计、封层索引、页与尾部摘要。每页要求八扇区同一来源且对齐连续。只在已分配、初始化的普通文件完整页中计候选。父根清单含继承的可定位文件，子根只计本代新来源。原位封层无压实搬迁。旧回执没有给未来的引用操作授予新权限。
- [文件选择](../scripts/matches.py)借鉴 [Sparse Indexing §3](https://www.usenix.org/legacy/event/fast09/tech/full_papers/lillibridge/lillibridge_html/index.html) 的样本投票和少量候选清单。[Extreme Binning](https://shiftleft.com/mirrors/www.hpl.hp.com/techreports/2009/HPL-2009-10R2.pdf#page=4) 用最小块标识作为文件代表。这里分开试整文件摘要、前缀首个唯一键和文件内抽样，避免把写完后才有的信息提前使用。[SiLo §3](https://www.usenix.org/legacy/events/atc11/tech/final_files/Xia.pdf) 将相似性与邻近关系结合，据此为[块对照](../scripts/segments.py)加入同上限的邻段。这里只移用检索思想，未复现备份系统。
- [汇总入口](../scripts/analyze.py)保留[逐波覆盖](coverage.csv)、[逐根分母](roots.csv)、[写入分类](writers.csv)、[变长文件](selectors.csv)、[固定段](segments.csv)。固定段的两种顺序共用相同的普通文件页集合，块组也获得筛选后的页，不用文件边界。控制按观察页检索的效果，未衡量实际块层自行排除元数据的代价。额外 1,024 页对照仅用于检验 1/64 单文件优势是否随段长消失，同时保留 1/16 和第 1、4 波，不逐根选优。
- [截断复核](../scripts/rewrite.py)保留[八次操作](rewrite.csv)，含未保存两路。[七轨迹复核](../scripts/rollouts.py)另以独立 QEMU 的留存输入核对 Prettier、Sphinx 和 Xarray 在 GRPO、BPO 与并发 TVCache 中的[54 条早晚后缀](rollouts.csv)，只做逻辑字节反例。保留 Xarray 退出码偏差和历史输出不一致，不并入 C。

## 批次与承诺

四图均为 `opt19-next/integrated`，构建 `6be21be02761…`，原镜像 Django `63e2e4d9ac42…`、Ruff `c3fe344b76ff…`。每 VM 2 vCPU、8 GiB，录制等待，原评分与终验。C 保留增量封层、主动交接、空闲页报告与 DAMON，KSM 不合并。实际读回 `full_overwrite=Y`、`handoff_mode=0`、`count_writes=N`、`discard_handoff=N`、`discard_sample=0`。原批检查独立上层、父退出、后继恢复、句柄释放与同机 FLUSH。不覆盖断电。所有诊断都可能改变缓存与波间时距，**本次无性能测量**。

| 原回执 | 逻辑图摘要前缀 | 组预算 GiB | 路径 / 保存 / 可比子根 | 工具 / 评分 | 终验通过 / 失败 |
| --- | --- | ---: | ---: | ---: | ---: |
| [Ruff PATR 长图 writers](../../post-fork-sharing/results/writers/receipts.csv) | f78afa5ed5f8 | 30.5 | 19 / 8 / 7 | 44 / 39 | 7 / 4 |
| [Ruff BPO branches](../../post-fork-sharing/results/branches/receipts.csv) | 05bb29888d58 | 30.5 | 17 / 4 / 3 | 90 / 3 | 13 / 0 |
| [Django PATR branches](../../post-fork-sharing/results/branches/receipts.csv) | e3205b34efa3 | 4 | 13 / 7 / 3 | 39 / 27 | 4 / 2 |
| [Django TVCache branches](../../post-fork-sharing/results/branches/receipts.csv) | 36e484bb6d8a | 2.25 | 22 / 2 / 1 | 136 / 0 | 18 / 2 |

四图共 21 个保存根，其中 7 个初始根、14 条可比保存边。另有 50 条未保存路径。预期失败全部保留。另用[首次 content 批](../../post-fork-sharing/results/receipts.csv)的同一 Ruff 长图 8 个根检验布局敏感性，未与主组合并。写入者和后继 DAX 只在 writers 逐页归因。其他批次空栏不作零值解释。未增加运行开关、工具命令、等待、同步、预热或模型采样。评测入口、工作负载及默认构建不变。

## 何时继续

1. **先问能否少留。** [原位封层](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L360-L380)已经核验正文 inode 不变和零正文复制。封层命中发生在普通写回后，不能抵扣首次缓存分配、写回或一笔本来不存在的封层正文复制。最小后续样例取 `g1r0 → g2r0`，用同一次稳定输入比较 C、纯块按内容引用和加文件定位。核算新后备实际少占块数，扣除旧来源延寿、索引与压实的新增占用。若新层无法返还空间且无相应后继物理共享，停止存储方向。若低预算优势仅在这一路成立，先查评分重建原因。
2. **再问能否安全引用。** 不同 LBA 引用旧来源前，须在原授权域固定只读来源身份、代次、偏移和长度，对同一版本逐字节确认，再将本根 LBA 映射提交。当前回执只有摘要和布局。无新增[来源租约](../../../IDAX_sandbox/src/agentenv/broker_io.rs#L113-L118)、[压实与回收](../../../IDAX_sandbox/src/storage/shared_compact.rs)保护、槽位、同一物理页或释放证明。失配、短页、代次变化、越权或发布失败均保留原写层。未能验证父退出、双后继独立覆盖、再次保存与恢复、最后租约释放前，不放大。有错读、泄漏或确认语义退化立即停止。
3. **写前判等另设条件。** 路径或旧读只能提示候选。截零立即可见，一次取得的稳定输入要供命中和回退共同使用，短写只发布成功前缀，失败不能复活旧字节。并发覆盖、可写映射和其他未证明的写方式走原路径。若仍须取得相同的私有 folio，或旧正文调入与核对抵消节省，停止主张避免首次分配。未验证相对 Shale 的性能或生产分布。

## 复算与检查

在仓库根使用本机留存的[写入者包](../../post-fork-sharing/results/WRITERS.md#原批复算)、[分支包](../../post-fork-sharing/results/BRANCHES.md#如何复核原回执)及[首次内容批](../../post-fork-sharing/results/ACCEPTANCE.md#复算)。只读原始私有输入，临时目录约需 4 GiB。使用系统 Python 3.12、GNU tar 和 zstd，独立七轨迹还需原夹具和只读 debugfs。输出目录必须尚不存在。原批以外的回执会被摘要检查拒绝。

~~~bash
set -euo pipefail
out=$(mktemp -d /data/idax-history-XXXXXXXX)
mkdir "$out/writers" "$out/branches" "$out/content"
batch=/data/idax-branches-9nVjO6s0
sudo -n cat /data/idax-writers-EklYc9fF-C/observations.tar.zst |
    tar --zstd --no-same-owner -xf - -C "$out/writers"
sudo -n cat "$batch/django-patr.tar.zst" |
    tar --zstd --no-same-owner -xf - -C "$out/branches"
for graph in django-tvcache ruff-bpo; do
    sudo -n cat "$batch/$graph.tar.zst" |
        tar --zstd --no-same-owner -xf - -C "$out/branches" \
            "replay/$graph/C/result.json" "replay/$graph/C/ram-verified.json" "replay/$graph/C/source-trace/"
done
sudo -n tar -C /data/idax-share-Flm4OgPA-C -cf - replay/ruff-patr-long/C |
    tar --no-same-owner -xf - -C "$out/content"
mod=improvements.history-reuse.scripts
/usr/bin/python3 -B -m "$mod.rewrite" "$out/branches" "$out/edits"
/usr/bin/python3 -B -m "$mod.analyze" "$out" "$out/seals"
/usr/bin/python3 -B -m "$mod.rollouts" "$out/paths"
for file in "$out"/{edits,seals,paths}/*.csv; do
    cmp "$file" "improvements/history-reuse/archive/${file##*/}"
done
~~~

核对后仅移除自己新建的临时目录。统一入口先跑 `evaluation/run.sh test`。下方 pytest 命令排除该入口已跑的两份测试。

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/history-reuse/tests \
    improvements/post-fork-sharing/tests evaluation/checkpoint/tests evaluation/workloads/tests \
    --ignore=evaluation/workloads/tests/test_entrypoint.py --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
git diff --check
~~~

## 检查结果与清理

- 统一入口 14 项，另选测试 154 项，合计 168 项通过，含本阶段 22 项。四图摘要、已有片段、三个阶段脚本入口、文档链接、SVG、表格列数与空白检查通过。仓库校验的 14 份锁定计划未变，另核对涉及的阶段计划及入口摘要。[本计划](../PLAN.md)的 SHA-256 前后均为 `6dc261b2659fc84433e7802275aaec5e06aeaa578b3f1a26356494c369e7047a`。
- 初次临时分段检查读取了仍在输出的中间文件，遇到 EOF，待写完后重算。早期比较按查询依次消耗预算，可能使尾部查询没有首次机会，改为先投票后邻段并分轮读取。叶子核对也改为只统计父文件有对应页的比较。修正后重算五张封层表，固定段主批 84 行和扩展前全部共有列核对一致。另逐页核对写入者与后继访问，复算截断和七轨迹表。首次布局检查在验收和段表生成前报告两个未就绪链接，补齐后通过。
- 本次只读旧批，没有创建 VM、快照、运行层、挂载或块映射。所有复算进程已结束，核对临时目录无打开文件、挂载和映射后，按归属清除本批约 4.9 GiB 的解压副本、中间索引、日志、表格和临时脚本。另两项复核的临时目录也已清除。原私有包、镜像、唯一输入和其他工作树改动保留。公开结果仅含汇总，不含正文、地址、逐页摘要或原始日志。

## 截断重写与缓存页

2026-12-19 · [探索计划](../PLAN.md) · [逐次重写](rewrite.csv) · [复算程序](../scripts/rewrite.py) · [原批次验收](../../post-fork-sharing/results/BRANCHES.md)

**两次整写产生 18 个完整页，16 个与直接父根同一文件的同偏移页摘要相等，合计 64 KiB。** 这 16 页的旧正文都来自父根映射的基底。每个新页都在观测到写入摘要之前加入普通缓存，随后分配了与旧页不同的盘块。能免去的首次分配仍未知。

### 同一代文件上的两次操作

`g0r2 → g1r2` 有两个不同的普通文件。各自在一个工具窗口内从头读到旧长度，观察到交接失效和截零，随后一次成功写入覆盖新长度。按动作序号计入等待。读、截零和写入返回列为事件序号，不能折算成时间。

| 工具 | 旧长 → 新长 B | 读 / 截零 / 写入返回 | 同偏移相等 / 不同整页 | 旧尾 → 新尾 B | 更换 LBA 含尾 | 两个直接后继都触及的相等页 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 39,907 → 40,627 | 58,607 / 58,610 / 58,652 | 9 / 0 | 3,043 → 3,763 | 10 / 10 | 2 |
| 5 | 40,387 → 40,696 | 69,743 / 69,750 / 69,792 | 7 / 2 | 3,523 → 3,832 | 10 / 10 | 1 |

- 两次成功写共 81,323 B。两个文件的相等整页都连在开头。第二个文件里变化的两页也未命中旧文件的其他整页。旧尾和新尾长度不同，无法用摘要判断共同前缀长度。整文件相等为零。
- 首次加页、首个成功 `write_end`、首个新分配、最后一次普通写完成的序号分别为 58,611 / 58,614 / 58,653 / 58,703 和 69,751 / 69,754 / 69,793 / 69,843。全部早于冻结 76,374。两次重写合计 20 个缓存新增事件，含尾页均确认普通写回。整页覆盖优化仍调用[底层写入准备](../../../idaxfs/linux/idax/native_cache.c#L919-L975)。
- 16 页均有同分支写回完成及初始化后的文件读或成功缺页。`g2r0` 和 `g2r1` 各观察到其中相同 3 页的 DAX 需求访问。这 3 页来自实际发布的新后备。按旧版本引用后是否仍有同样的访问、能否少占物理页都未知。

### 同图换路径与代次

在相同图的其余后继里，另有六次既有文件截零后整写。下表每条路径独立对自己的直接父根计数。跨行不去重，不把不同路径的旧页互相授权。

| 父 → 子 | 旧整页来源 | 次数 | 同偏移相等 / 新整页 | 不同 / 对应旧页非整页 | 封层确认相等 | 直接后继数 / 全部触及的相等页 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| g0r3 → g1r3 | 基底 | 2 | 16 / 18 | 2 / 0 | 16 | 1 / 16 |
| g1r3 → g2r2 | 父根本代增量 | 2 | 16 / 19 | 2 / 1 | 16 | 2 / 3 |
| g0r0 → g1r0 | 基底 | 1 | 9 / 9 | 0 / 0 | 被剪 | 无 |
| g0r1 → g1r1 | 基底 | 1 | 9 / 10 | 0 / 1 | 被剪 | 无 |

**确实存在增量再写。** `g2r2` 同一工具窗口改写两个文件，父根两文件的 18 个完整页全由 `g1r3` 新增。第一份缩短 1 B，仍有 7 页相等。另一份从 40,840 B 增至 40,967 B，旧尾所在位置变成完整页。新尾只剩 7 B。不能取旧尾之后的无效字节补成旧整页。被剪两路仅核到写回与原退出边界，表中封层与后读留空。

### 如何排除误判

1. 采用同一 [C 组回执](../../post-fork-sharing/results/branches/receipts.csv)和[分支事件](../../post-fork-sharing/results/branches/streams.csv)。`opt19-next/integrated` 构建 `6be21be02761…`，Django PATR 图 `e3205b34efa3…`，每 VM 2 vCPU、8 GiB，整组 4 GiB，录制等待。用[共同解码](../scripts/observations.py)复核反馈、RAM 审计、索引、布局及来源摘要。13 条路径按父冻结游标、回放身份、动作边界和事件摘要核对。四个初始根没有父文件清单，仅供各自后继查询。保留 6 次终验中的 2 次预期失败。没有拼接旧 W、零等待轨迹或其他 C 批次。
2. 对每个有父根的分支按设备内的 inode、代次和文件逻辑页关联，在冻结或原退出边界之前核对所有截断后成功写入字节。只接纳从父根继承、未换代且只观察到一次失效、一次截零、一次成功普通写的对象。排除重建、替换、共享可写映射及无法确认的写入。逐页要求缓存新增与成功写同帧，成功长度与有效长度吻合。用[写入与写回摘要](../../../evaluation/checkpoint/probes/branches.h)、新分配、提交扇区、请求完成和初始化转换核验，再与冻结 extent、整文件含尾摘要交叉核对。基底及父根新写按来源槽位和代次区分。被剪分支不要求子根。任何证据矛盾都中止这份固定回执的复算。
3. `full = same + different + no_old_full`。仅取完整非零页。`elsewhere` 单列没有同偏移命中、但能在同一旧文件其他整页找到的出现次数。`unique_same` 只在本次操作内去重。`moved_including_tail` 比较两版都存在的页位，包含旧尾，不把新增长的页算成换址。`same_dax_any/all` 是事后与直接后继命令内[需求读或需求缺页](../../../idaxfs/linux/idax/native_cache.c#L1145)的交集，按绑定、代次、来源身份及后备偏移核对，排除预取。只表明访问该来源页，不能推断命中次数或完整读取字节数。
4. [探针](../../../evaluation/checkpoint/probes/probe.c#L170-L189)在进入 `write_end` 时读取已复制数据，成功返回后才发布记录。写前缺少稳定输入、旧页租约、逐字节比较与用户缓冲变动证据。成功返回长度也不能还原原请求长度或失败调用。若继续研究，应先用截零后立即读、失败、短写和并发改写验证可见性。截零立即生效，旧版本只供内部候选查询。命中和回退必须消费同一份实际输入，仅发布成功前缀。尾页、冲突和来源失效走普通路径。若仍需相同私有页维持语义，停止主张避免首次分配。

### 复算和清理

原包 SHA-256 为 `ab0f781ba27c8529ecdfc11847f09b98bde8251a8d5b37dee6da21afba5e18ff`。在仓库根执行。输出目录须尚不存在。

~~~bash
set -euo pipefail
batch=/data/idax-branches-9nVjO6s0
out=$(mktemp -d /data/idax-rewrite-XXXXXXXX)
sudo -n tar --zstd -xf "$batch/django-patr.tar.zst" -C "$out"
sudo -n /usr/bin/python3 -B -m improvements.history-reuse.scripts.rewrite "$out" "$out/tables"
sudo -n cmp "$out/tables/rewrite.csv" improvements/history-reuse/archive/rewrite.csv
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/history-reuse/tests/test_rewrite.py
~~~

核对后只清除自己新建的解压和输出目录。本次复算无新 VM、快照、挂载、驱动映射或性能测量，临时副本已移除，原私有包保持不变。
