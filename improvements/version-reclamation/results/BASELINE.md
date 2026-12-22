# Ruff 第 2 波的压实与跨根复用机会

2026-12-18 · [优化与测试计划](../PLAN.md) · [上一阶段测量口径](../../file-lifecycle/results/MEASUREMENTS.md#布局和回收期限) · [布局回执摘要](../../file-lifecycle/results/layout_run.csv)

**同一来源有 198.15 MiB 可能被两个兄弟根重复读取。** 这是在释放得到授权并触发压实的假设下，比较逐根压实与按并集压实所得的差额。现有 C 的 8 次保存均未压实，压实读取和复制都是 0 B。

## 多少释放会改变压实决策

沿用 opt19-next 的 [Ruff patr-long](../../file-lifecycle/results/graph.csv) 布局诊断，录制等待、整组 30.5 GiB，原图 5 代。第 2 波的 `g2r0` 和 `g2r1` 都从 `g1r0` 恢复。两根引用同一份父代增量正文，文件长度 964,108,288 B，合 235,378 个 4 KiB 页。下表只统计这一来源。已索引和空闲页取自冻结索引和同根 ext4 分配位。

| 子根 | 已索引页 | 其中空闲页 | 触发压实至少须撤销的页数 | 占空闲页 | 若全部空闲页获授权，剩余页数 | 剩余 MiB | 存活率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `g2r0` | 222,800 | 170,545 | 152,187 | 89.24% | 52,255 | 204.12 | 22.20% |
| `g2r1` | 221,947 | 171,220 | 151,334 | 88.39% | 50,727 | 198.15 | 21.55% |

[默认选择策略](../../../IDAX_sandbox/src/storage/shared_compact.rs#L64-L109)在槽位充足时要求来源存活率严格低于 30%，并且低存活率来源的失效量合计至少 32 MiB。假设空闲引用全部获准撤销，第 0、1 波的最低存活率仍分别为 99.95%、72.79%，未触发压实。第 2 波首次改变决策，上述来源剩余至多 70,613 页就满足两项条件。固定原映射和来源长度，分别需要合法撤销至少 594.48、591.15 MiB。只计该根、该来源的有效撤销，整盘 DISCARD 流量无法替代。

## 共同偏移能保留多久

假定每个空闲页都获得有效、有序、未被同址复用覆盖的释放授权。按设备、inode、来源代次和正文偏移识别同一页。逐根压实要读 102,982 页（402.27 MiB），并集为 52,256 页（204.125 MiB）。交集 50,726 页，占逐根逻辑读取的 **49.3%**。这是两根均决定搬迁、能共用一次读取的估计，未计发布、同步、索引、等待和保留旧来源的成本。[压实读后会跳过全零页](../../../IDAX_sandbox/src/storage/shared_compact.rs#L264-L345)，实际写出、磁盘净释放、宿主 I/O 和物理页共享都要另测。

在未经改动的原轨迹上，第 3 波仍有 49,602 个交集页（193.76 MiB）被至少一个根分配并引用。这只检查存活期，不能据此预知入选根、推断已重读，或把后续波次的原映射继续当成压实后的布局。[原分组估算](../../file-lifecycle/results/groups.csv)的 `extra_exit_bound` 只计算整组退出上限，没有把假设的释放反馈给压实。本次只读复算也未改变任何块的读写语义。

## 同批的两条独立线索

- 8 次完整创建累计 28.256 s，其中 [RAM 发布](../../../IDAX_sandbox/src/agentenv/ram_publish.rs#L207-L229)重新计算摘要 11.823 s（41.84%），处理 16,317.36 MiB，复用摘要 0 B。这段时间已经计入创建。分支可以并发，不能折算为整图加速，也不含回放后的独立核验。
- 7 个非初始根的新来源中，识别出 1,396,357 个普通文件页，其中 188,425 页（736.04 MiB）的块地址与直接父根增量索引重叠。按根计数，排除基底。冻结末态无法确认首次写入时的旧值、写入顺序或实际复制量。

## 只读复算

在原测量机的仓库根运行。仅 `cat` 使用 `sudo -n` 读取指定私有批次。先按原表核验结果与波次清单，再按文件名排序，核验 9 份索引和 8 份 ext4 记录的组合摘要。解码复用 [Layout](../../file-lifecycle/scripts/edges.py) 和[文件范围识别](../../file-lifecycle/scripts/grouping.py)。无私有输入时可用表中页数复核算术，无法从公开汇总表还原偏移交集。

~~~bash
/usr/bin/python3 -EB - <<'PY'
import csv, importlib, json, subprocess
from collections import Counter
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from evaluation.workloads.runner.ram_verify import validate_timing

pkg = "improvements.file-lifecycle.scripts."
Layout = importlib.import_module(pkg + "edges").Layout
file_runs = importlib.import_module(pkg + "grouping").file_runs
base = Path("/data/idax-life-layout-20261218-030019-2976638/replay/ruff-patr-long/C")
ref, = csv.DictReader(Path("improvements/file-lifecycle/results/layout_run.csv").read_text().splitlines())

def read(name):
    return subprocess.check_output(["sudo", "-n", "/usr/bin/cat", "--", base / name])

result, manifest = read("result.json"), read("source-trace/waves.jsonl")
assert sha256(result).hexdigest() == ref["result_sha256"]
assert sha256(manifest).hexdigest() == ref["trace_sha256"]
run = json.loads(result)
waves = list(map(json.loads, manifest.splitlines()))
roots = {k: r for w in waves for k, r in w["saved"].items()}
assert run["graph_id"] == ref["graph"] and run["build_id"] == ref["build"]
assert all(w["graph"] == ref["graph"] and set(w["held"]) == w["saved"].keys() for w in waves)

class Trace(dict):
    def __truediv__(self, name):
        return SimpleNamespace(read_bytes=lambda: self[name])

names = {n["generation"] + ".nodes" for r in roots.values() for n in r["nodes"] if n}
names.update(k + ".ext4" for k in roots)
assert all(Path(n).name == n for n in names)
trace = Trace((n, read("source-trace/" + n)) for n in sorted(names))
digest = sha256(b"".join(sha256(data).digest() for data in trace.values())).hexdigest()
assert digest == "c9d5f15c7d93fcef72a5021c6b5f6547fae10b1e2f4ff2fbab56d9eeeec4a949"

saves = [e for e in run["events"] if e["kind"] == "SNAPSHOT"]
parents = {e["branch_id"]: e["parent_branch_id"] for e in run["events"] if e["kind"] == "FORK"}
assert len(saves) == len(roots) == 8 and len(parents.keys() & roots.keys()) == 7
assert parents["g2r0"] == parents["g2r1"] == "g1r0"
for e in saves:
    assert e["dax"]["capture"]["compaction"] is None
    validate_timing(e, stream=False)
print("create s", sum(e["create_ns"] for e in saves) / 1e9)
for field in ("ram_rehash_ns", "ram_rehash_bytes", "ram_reused_bytes"):
    print(field, sum(e["timing"][field] for e in saves))

index, sources, kept = {}, {}, {}
regular = overlap = 0
body = roots["g1r0"]["sources"][2]
key = (*body["identity"], body["generation"])
size = body["bytes"]
print("source bytes", size)
for k, root in roots.items():
    layout = Layout(trace, k, root)
    index[k] = set(layout.index)
    sources[k] = set(layout.sources.values())
    if k in parents:
        fresh, = sources[k] - sources[parents[k]]
        blocks = {b for b, (s, _) in layout.index.items() if s == fresh}
        _, files = file_runs(layout, blocks)
        regular += len(files)
        overlap += len(files & index[parents[k]])
    if k in ("g0r0", "g1r0", "g1r1", "g2r0", "g2r1"):
        assert max(len(root["sources"]), len(root["nodes"])) < 24
        assert all(layout.allocated(b) is not None for b in layout.index)
        used = Counter(s for b, (s, _) in layout.index.items() if layout.allocated(b))
        live = {s: used[s] * 4096 / root["sources"][i]["bytes"] for i, s in layout.sources.items()}
        assert {s for s in live if live[s] < 0.30} == ({key} if k in waves[2]["held"] else set())
        print(k, "min live", min(live.values()))
    if k in ("g2r0", "g2r1", "g3r0", "g3r1"):
        assert layout.sources[2] == key and root["sources"][2]["bytes"] == size
        refs = {b: o for b, (s, o) in layout.index.items() if s == key}
        assert len(refs) * 8 == root["source_sectors"][2]
        assert all(layout.allocated(b) is not None for b in refs)
        kept[k] = {o for b, o in refs.items() if layout.allocated(b)}
        if k in waves[2]["held"]:
            threshold = len(refs) - (3 * size - 1) // (10 * 4096)
            assert size - (len(refs) - threshold) * 4096 >= 32 * 2**20
            print(k, "indexed, free, required", len(refs), len(refs) - len(kept[k]), threshold)
a, b = kept["g2r0"], kept["g2r1"]
later = kept["g3r0"] | kept["g3r1"]
print("intersection, union, surviving", len(a & b), len(a | b), len(a & b & later))
print("file pages, overlap", regular, overlap)
PY
~~~
