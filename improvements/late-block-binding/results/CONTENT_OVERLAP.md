# 独立写出的文件页有多少内容相同

2026-12-19 · [现有架构](../../../docs/design/08-paper-narrative.md) · [旧 W 写回与自然重读](BASELINE.md#从第一次写入到两代自然重读) · [诊断回执口径](../../handoff/results/MEASUREMENTS.md)

**在 Django 同一初始任务的两次独立执行中，1,218 个已安装的非零页里有 1,217 个内容摘要相同，408 个对应不同的虚拟盘块号。** 这是同一任务跨运行的可重复性证据。实际不同分支是否也有这个量级、是否同时读到它们，仍未测量。这次只读复算旧数据，没有运行虚机或改动内核，也没有验证[原计划](../PLAN.md)要求的可写页原位转交。

## 两个不同的问题

[W、T、B 和 TB](../../STATUS.md)均已执行普通写回。W 提供基本的写回后交接，T 处理旧 RAM 页，B 改变后台写回水位，TB 组合两项机制。比较前检查同一应用的构建、图、镜像、反馈及预算一致。先排除全零页，再按目标侧每个已安装页，在另一侧已安装样本中查找同一 4 KiB 内容摘要。若有多个候选，任一虚拟盘块号相同就归入同址。

| Django 对照 | 目标侧页数 | 有摘要匹配 | 其中同址 | 其中异址 |
| --- | ---: | ---: | ---: | ---: |
| 一次 W 执行，`g0r2 → g1r2` | 97 | 8 | 0 | 8 |
| 一次 T 执行，`g0r2 → g1r2` | 97 | 8 | 0 | 8 |
| 分别执行 W 与 T，同一初始路径 `g0r2` | 1,218 | 1,217 | 809 | 408 |
| 分别执行 W 与 T，同一后续路径 `g1r2` | 97 | 41 | 0 | 41 |

前两行只检查下一代重新安装的页与父代安装集合的交集。沿用父代只读来源、没有重新安装的读者另见[跨代读者表](history_edges.csv)。后两行只能说明同一任务可产生相同内容。即使所有匹配均可复用，首个保存点涉及的单份正文也只有约 4.75 MiB，不能据此估计应用加速。

**Ruff 不支持同样的外推。** 两个保存点的 W 非零样本分别为 402 和 1,560 页，交集为零。W 与 B 在对应位置各匹配 6 页，W 与 TB 各匹配 3 页。Ruff 每 128 页取一页，两边采样位置可能错开。不能用这些结果估算全量匹配率，也不能把 96 个文件被截断后的块复用量当成内容匹配量。

## 独立于可写内存接管的假设

分支各自完成普通写回。宿主只在允许共享的同一任务范围内，对已收到的完整非零页核对内容。摘要用于查找候选，逐字节一致且来源已不可变才建立引用。各分支保留自己的 ext4 元数据、虚拟盘块号和恢复根。块索引若能指向同一后备对象的同一偏移，后继就有机会通过只读 DAX 共用一份宿主页。原分支再写必须另建私有版本。整个过程不接管运行中 VM 的可写 RAM，也不省掉首次普通写回。

最先要测的是 [Django PATR 冻结图](../../../evaluation/workloads/graphs/django-patr.json)同一波独立启动的 `g0r0…g0r3` 及其各自的直接后继。排除镜像和继承页，核对不同分支独立写成的相同页、后继自然重读的交集与重叠驻留时间。Ruff 用同口径的完整页流，保留失败与未观测项。若交集很小，停止扩大。

单独按内容合并存储已有强对照。要检验额外价值，就给宿主块去重同样的索引与只读 DAX 能力，单独比较等到检查点才共享和写回后、首次分叉前就能重新共享。后者需要另证文件页清洁、当前版本有效和后续写入隔离。在相同资源与恢复承诺下，若没有减少重复驻留或任务成本，结论限于存储去重。

## 复算

在原测量机的仓库根运行。按[公开回执](../../handoff/results/receipts.csv)核对五份已归档结果文件，根据[采样表](../../handoff/results/targets.csv)核对分母与摘要。只读原批次的结果 JSON，不导出页地址、摘要、正文或日志。这里复用[原诊断的文件与扇区验证](../../../evaluation/checkpoint/pages.py#L68-L102)，没有重新读取原始正文做逐字节比较。数字三元组依次为摘要匹配、同址、异址。

~~~bash
/usr/bin/python3 -B - <<'PY'
from pathlib import Path
import csv, json, subprocess
from hashlib import sha256
from collections import defaultdict

root = Path("improvements/handoff/results")
def rows(name):
    with (root / name).open() as f:
        return list(csv.DictReader(f))

receipts = {r["case"]:r for r in rows("receipts.csv")}
targets = {(r["case"],r["branch"]):r for r in rows("targets.csv")}
zero = sha256(bytes(4096)).hexdigest()
def samples(app, arm, cuts):
    key = f"diagnostic/{app}/{arm}"
    r = receipts[key]
    w = receipts[f"diagnostic/{app}/W"]
    assert all(w[f] == r[f] for f in ("build", "graph", "parent_graph", "image",
                                      "input_digest", "feedback_sha256", "cap_gib"))
    file = Path("/data/idax-opt19-next") / key / "result.json"
    raw = subprocess.check_output(["sudo", "-n", "cat", str(file)])
    assert sha256(raw).hexdigest() == r["sha256"]
    items = json.loads(raw)["next_samples"]
    out = []
    for cut in cuts:
        item, t = items[cut], targets[key,cut]
        pages = item["pages"]
        assert item["digest"] == t["sample_sha256"]
        assert len(pages) == int(t["samples"]) and int(t["lost"]) == 0
        index = defaultdict(list)
        for p in pages:
            assert p["installed"] and p["source_match"] and p["sector_match"]
            assert p["original_sha256"] == p["source_sha256"]
            if p["original_sha256"] != zero:
                index[p["original_sha256"]].append(p["sector"])
        print(key, cut, "stride, sampled, nonzero", t["stride"], len(pages),
              sum(map(len,index.values())))
        out.append(index)
    return out

def compare(a,b):
    hits = [s in a[h] for h in b if h in a for s in b[h]]
    return len(hits), hits.count(True), hits.count(False)

for app, other, cuts in [("django", ("T",), ("g0r2","g1r2")),
                         ("ruff", ("B","TB"), ("trunk1","trunk2"))]:
    w = samples(app,"W",cuts)
    print("W parent to child", compare(*w))
    for arm in other:
        t = samples(app,arm,cuts)
        print(arm,"parent to child",compare(*t))
        print("W to", arm, [compare(a,b) for a,b in zip(w,t)])
PY
~~~
