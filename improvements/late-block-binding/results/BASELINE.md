# 延迟块绑定的起点验证

2026-12-19 · [验证计划](../PLAN.md) · [论文假设](../../../docs/design/09-late-block-binding.md) · [逐事件重读核验](#从第一次写入到两代自然重读)

**真实路径里确实有先写成、后分配盘块、再由后继读取的文件页。** 首测选 Django `g0r2 → g1r2`。现有 W 路径仍执行普通块写回，没有任何一页已被证明按引用提交。本次只读复算，未改动运行路径或重新计时。

## 哪些页值得跟踪

取[原页接管阶段的 W 回执](../../page-cache-ownership/results/receipts.csv)，同一构建 `6be21be02761…`，每台 2 vCPU、8 GiB，Django 与 Ruff 整组预算分别为 4 与 30.5 GiB。采用同机恢复，保留原刷盘语义。两个诊断片段和相应整图的逻辑摘要均与当前冻结输入一致。

| 保存点 | 有效修改页 | 待写回 | 其中仍延迟分配 | 延迟分配且整页写过 | 延迟分配且被直接后继重读，括号内为整页写过 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Django `g0r2` | 1,541 | 1,333 | 1,333 | 1,001 | 1,333（1,001） |
| Django `g1r2` | 47 | 0 | 0 | 0 | 0（0） |
| Ruff `trunk1` | 431,985 | 151,041 | 151,040 | 148,854 | 14,993（14,381） |
| Ruff `trunk2` | 234,167 | 83,564 | 83,564 | 82,647 | 片段内无后续应用命令 |

[逐组计数](../../page-cache-ownership/results/pages.csv)按保存点内的文件页版本去重。“整页写过”指成功写入的范围并集覆盖 4 KiB，允许多次完成。[重读](../../../evaluation/checkpoint/probes/records.py#L53)只计算命令窗口中原版本失效前的文件读或缺页，不要求读满整页。仅建立映射不计。此处的两条有重读数据的边各有一个直接应用后继，事后审计不计入。

- **Django 可以直接确定交集。** `g0r2` 所有有效修改页都来自本代新文件。待写回集合的三个子集 `all_delayed`、`allocated_unwritten_after`、`read_all_dirty_pending` 各有 1,333 页，均覆盖全集。其中 1,001 页写满，且未记录换页。第二个子集表示扫描后观察到新分配、未初始化映射、转换责任和普通写请求配对。它不能证明转换已成功或宿主有权接管。[分组实现](../../page-cache-ownership/scripts/analyze.py#L83-L158)
- **Ruff 能排除唯一的例外。** `trunk1` 只有 1 个待写回页未标记延迟分配。[旧筛选](../../page-cache-ownership/scripts/opportunity.py#L28-L46)的唯一 `guest_upper` 必然属于它，[目标记录](../../page-cache-ownership/results/targets.csv#L3)的读者数为 0。因此后继重读的 14,993 个待写回页都曾延迟分配。未据此推断它们都属于新文件、没有换页或适合撤写。
- **规模与收益分开。** Ruff 两次合计 234,604 / 234,605 个待写回页仍在延迟分配，占全部 666,152 个有效修改页的 35.22%。其中 231,501 页写满。未对页池、提前写盘、可转交率或性能作估计。历史 W 与新构建只可比较统计口径，页号和身份必须在新批次重新确定。

## 一个必须被拒绝的样本

[Django `g1r2` 的真实 `.pyc` 样本](../../page-cache-ownership/results/targets.csv#L2)有两位读者，文件和块读都通过，来源与扇区匹配。按本批事件序号，写入记录为 63,490，分配为 63,514，普通写请求在 63,527 发出、63,535 完成，63,539 已观察到初始化映射。[冻结前扫描](../../page-cache-ownership/results/cuts.csv#L3)到 72,542 才开始，原地址另导出了 4,096 B 正文。

所以“冻结期间未写该页、恢复读值一致”会误判这个样本。新验证必须从该页首次写入跟踪到实际后备，明确将这个旧样本归入普通写回。

## 在仓库根只读复算

无需 VM、模型凭据或原始私有事件。命令核对已公开汇总表的分母、交集推导与反例顺序。未从原始事件重新生成表格。

~~~bash
/usr/bin/python3 -B - <<'PY'
import csv
from pathlib import Path
from evaluation.checkpoint.run import fragment

root = Path("improvements/page-cache-ownership/results")
def rows(name):
    with (root / (name + ".csv")).open() as f:
        return list(csv.DictReader(f))

receipts = rows("receipts")
assert {r["app"] for r in receipts} == {"django", "ruff"}
assert len({(r["build"], r["kernel_sha256"]) for r in receipts}) == 1
for r in receipts:
    g = fragment(r["app"], True)
    assert r["arm"] == "W" and r["graph"] == g["digest"] and r["parent_graph"] == g["source"]
    assert r["cleanup"] == r["verified_ram"] == r["durable_flush"] == "True"
    assert r["confirmation"] == "same_host"
assert all(int(r["missed"]) == 0 for r in rows("streams"))

data = {}
for r in rows("pages"):
    group = data.setdefault(r["branch"], {})
    assert r["group"] not in group
    group[r["group"]] = (int(r["pages"]), int(r["full"]))
for branch in ("g0r2", "g1r2", "trunk1", "trunk2"):
    d = data[branch]
    print(branch, *(d[k][0] for k in ("live", "dirty_pending", "all_delayed", "guest_upper")),
          d["all_delayed"][1], d.get("read_all_dirty_pending", "未列"))
d = data["g0r2"]
assert d["new"] == d["live"]
assert d["dirty_pending"] == d["all_delayed"] == d["allocated_unwritten_after"] == d["read_all_dirty_pending"]
assert d["replaced"][0] == data["g1r2"]["dirty_pending"][0] == 0
t, = [r for r in rows("targets") if r["role"] == "guest_upper"]
d = data["trunk1"]
assert d["dirty_pending"][0] - d["all_delayed"][0] == d["guest_upper"][0] == 1
assert t["branch"] == "trunk1" and int(t["readers"]) == 0
print("Ruff", [sum(data[b][k][0] for b in ("trunk1", "trunk2"))
               for k in ("live", "dirty_pending", "all_delayed", "guest_upper")])
p, = [r for r in rows("targets") if r["role"] == "pyc"]
cut, = [r for r in rows("cuts") if r["branch"] == p["branch"] == "g1r2"]
seq = [int(p[k]) for k in ("write", "allocated", "pre_bio", "first_issue", "done", "initialized")]
assert all(a < b for a, b in zip(seq, seq[1:] + [int(cut["S"])]))
assert p["both_file_block"] == "True" and int(p["ram_target_bytes"]) == 4096
print("pyc", seq, cut["S"], p["ram_target_bytes"])
PY
~~~

## 从第一次写入到两代自然重读

2026-12-19 · [只读计划](../PLAN.md) · [汇总表基线](#哪些页值得跟踪) · [旧 W 回执](../../page-cache-ownership/results/receipts.csv) · [逐事件复算](../scripts/history.py)

**同一条选择规则会碰到两种写回顺序。** Django 第一代首次写满的新文件首页在冻结前扫描结束后才完成普通写，第二代的首个同类页面在扫描前已经写完。两页都有来源匹配的 DAX 重读和 4,096 B 重复 RAM 正文。旧 W 路径不能通过按引用提交的验收。

### 先看反例，再看第一条机会

[按写入顺序取样](history_first.csv)时，从本代新建普通文件开始，用设备、inode、代次和页号关联页缓存加入事件 `+` 与成功的 `write_end` 事件 `w`，要求观测到同一 guest 帧。`first` 取首个匹配页，`first_full_head` 取第一页首次写就完成 4 KiB 的首个文件。遇到失效也保留原选择。此时尚未查找读者。记录序号从 1 开始，0 表示未观测。原探针没有记录写入请求到达时的长度，不能把事后成功的长度当成写前信息。

| Django 新文件首页 | 加页 | 成功写满 | 冻结前扫描此页 | 未初始化分配 | 进入 bio 路径 | 普通请求发出 / 完成 | 再见已初始化映射 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `g1r2` 的首个整页 | 63,489 | 63,490 | 72,554 | 63,514 | 63,515 | 63,527 / 63,535 | 63,539 |
| `g0r2` 的首个整页 | 1,284 | 1,285 | 41,833 | 43,163 | 43,164 | 43,241 / 43,380 | 43,418 |

- 第二代首个整页正好是旧[反例](../../page-cache-ownership/results/targets.csv)中的 `.pyc`。两路文件与直接块读的摘要都匹配。其普通写完成早于[扫描起点](../../page-cache-ownership/results/cuts.csv) 72,542。复算先验证这一页，只有提交前记录或不完整的扇区请求时判为未知。完整普通写足以排除免传正文。
- 第一代第一个匹配页只写了 283 B。随后首个写满的首页在扫描时仍为延迟分配，已确认普通写请求覆盖八个扇区并成功完成。所有三条后续应用路径均记录到同一封层来源偏移的 DAX 需求访问。
- Ruff 两次保存的首个整页都在扫描前完成过普通写。`trunk1` 那一页在首次写满后还有改写，`trunk2` 那一页到扫描时已失效。只持有第一条命中并不能保证它活到冻结。

### 分母和交集

[逐切点表](history.csv)以应用命令内成功修改的文件页为单位，同页的多次写合并范围，失效后重建另计。额外写入次数见 `rewrites`。首列包含切点前已失效的页版本。四个切点均未记录文件身份不明或已无链接的剩余页。Ruff 第二个保存点的 2 个有效页无法确认完整 I/O，已在 `io_unknown` 单列。

| 保存点 | 修改页版本 | 失效 | 有效 | 其中扫描前写完 | 仍延迟分配 | 延迟且写满 | 进一步核对后 | 其中首次即写满 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Django `g0r2` | 1,543 | 2 | 1,541 | 208 | 1,333 | 1,001 | 1,001 | 1,001 |
| Django `g1r2` | 49 | 2 | 47 | 47 | 0 | 0 | 0 | 0 |
| Ruff `trunk1` | 537,387 | 105,402 | 431,985 | 280,944 | 151,040 | 148,854 | 146,144 | 112,556 |
| Ruff `trunk2` | 257,637 | 23,470 | 234,167 | 150,601 | 83,564 | 82,647 | 73,028 | 42,528 |

进一步核对要求新文件、加页与首次写身份一致、直到切点未见换页。扫描时检查页与 buffer 脏、有效、延迟分配、guest 排他、无有效扇区和额外 inode 标志。随后要求同页未见更早提交、扫描后新分配未初始化块、转换责任、配对普通请求及完成后的初始化映射。Ruff 两切点分别去掉 2,704 和 9,619 个换页或身份不确定页，第一切点另去掉 6 个扫描时未满足排他的页。Django 首切点核对通过的页累计有 3 次重新排队，Ruff 两切点有 77,923 和 28,433 次，按受影响页计，单次请求可以涉及多页。

Ruff 两切点 128,872 个失效版本中，127,358 个未见提交前事件，1,512 个确认完成过普通写，另 2 个归属不明。这批数据不能证明短命页从未分配、从未传输或没有宿主提前写盘。扫描时的延迟位和排他位也不能证明首次写入时就有安全的页池后备，或证明已完成宿主撤写。ext4 转换结果依据后续映射间接核对，详见[原探针边界](../../page-cache-ownership/results/EXT4.md)。

### 原封层来源的实际需求读

[逐边交集](history_edges.csv)先用原版本失效前的文件读或成功缺页确认自然需求，再与[安装样本](../../../evaluation/checkpoint/pages.py)及命令窗口内的 [DAX 访问](../../../idaxfs/linux/idax/native_cache.c)求交。样本须匹配写入帧、扇区、已发布来源和摘要。读者按自己恢复根的绑定与代次解析，核对宿主来源对象和页偏移，只计需求读和缺页，不计预取。这里匹配的是版本及访问范围，没有对每一次文件调用单独归因。

- Django `g0r2` 的 1,001 页全部通过核对，均由 `g1r2` 自然重读，全部另有旧帧正文进入 RAM，合计 4,100,096 B。中间代冻结前有两个文件截零并释放，涉及其中 25 页。沿此冻结前缀继续检查，`g2r0` 和 `g2r1` 都读到剩下相同的 976 页。中间代的写入和失效仍会终止旧版本，恢复后的读数不包含中间代自己的读，也不包含审计分支。
- Ruff `trunk1` 的延迟整页中有 14,381 页被 `trunk2` 重读，进一步核对后仍有 14,341 页，其中 14,122 页首次即写满。这个交集没有对应的 W 安装样本，原来源 DAX 和重复 RAM 数量均未知。`trunk2` 没有后续应用命令，73,028 页中有 412 页匹配安装样本，278 页重复导出，72,616 页缺少确认。Ruff 的采样间隔为 128，不能外推全量。表中 `dax` 与 `repeated` 只计实证交集，需同时看 `unsampled_read` 和 `ram_unknown`。

这里的来源身份从已发布块版本开始。旧 W 的写前宿主后备未知，所有核对通过的页都发生过普通块写。没有测量新机制的绑定、回退、总传输、主机写盘或性能。

### 复算与检查

用保留的 W 批次目录作为 `batch`，其下必须有 `ownership/{django,ruff}/W`。只读核验结果摘要和[各分支流摘要](../../page-cache-ownership/results/streams.csv)，复用实际图、开关读回、父退出、RAM、反馈和独立请求统计的核验。输出目录须尚不存在。下列命令从仓库根执行，使用对私有批次有读取权限的账户。

~~~bash
out=$(mktemp -d)
/usr/bin/python3 -B -m improvements.late-block-binding.scripts.history "$batch" "$out/history"
for table in history history_first history_edges; do
    cmp "$out/history/$table.csv" "improvements/late-block-binding/results/$table.csv"
done
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/late-block-binding/tests/test_history.py
~~~

没有私有回执时仍可运行 10 项回归，并用[公开表基线](#哪些页值得跟踪)复查分母和反例。原始事件、页身份和宿主范围不随结果表发布。
