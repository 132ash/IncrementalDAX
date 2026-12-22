# 两张探索图的历史回执复核

2026-12-18 · [优化与测试计划](../PLAN.md) · [图规模](../../evidence/graphs.csv) · [整图成本](../../evidence/pairs.csv)

核对 opt18 的四份已完成回执，均使用录制等待、自然缓存策略和原图释放顺序。**22 次保存中，0 次触发压实，压实复制量为 0 B。** 因此不能把受控实验中相对整体压实的收益套到这些图上。本次没有启动 VM、修改策略或测量新版本性能。

| 冻结图 | 组 | 组预算 GiB | 保存 / 派生 | 历史墙钟 s | 各次整波释放后退出保留根集合的增量正文文件长度之和 MiB |
| --- | --- | ---: | ---: | ---: | --- |
| Django PATR | C | 4 | 7 / 9 | 77.00 | 19.738、10.156、10.438 |
| Django PATR | M | 4 | 7 / 9 | 74.18 | 19.734、10.152、10.410 |
| Ruff BPO | C | 30.5 | 4 / 16 | 577.25 | 2,618.383 |
| Ruff BPO | M | 30.5 | 4 / 16 | 549.95 | 2,618.090 |

[执行器](../../../evaluation/workloads/runner/engine.py#L328-L375)在每波先保存新根、退出本波 VM，再按原图释放句柄。以本波释放前后所有保留根的[来源表](../../../evaluation/workloads/runner/vm/dax_evidence.py#L39-L51)为准，排除基底，按宿主设备和 inode 在同一时点去重。最后一列仅累加从整个集合消失的文件长度。仍被后继根引用的文件不计入，即使部分扇区已失效。

- Django 在前三次释放后分别还持有 2、1、0 个根。前两次可观察旧来源何时退出，后继还能否恢复。
- Ruff 的四个根都保留到最后一波。末轮删除所有快照不能证明在探索期间节省了空间。短图的两个保存点也[没有触发压实](../../handoff/results/cuts.csv)。
- 文件长度无法反映实际分配量、文件内失效范围、未关闭的句柄或未排空的映射。回执也没有逐页记录 GC 前后的物理共享。以上数字仅用于选实验和估算时长，不能计作已回收空间。

## 复算

从仓库根运行。需能读取已归档的 opt18 私有回执。命令只通过 `sudo -n` 读取四个指定的 `result.json`，其余核对在当前用户下完成。无原回执时可从公开表复核规模、运行标识和时间，压实与来源明细需要原回执。

~~~bash
/usr/bin/python3 -B - /data/idax-opt18 <<'PY'
import csv, hashlib, json, subprocess, sys
from pathlib import Path
from evaluation.workloads.runner.audit import check_policy
from evaluation.workloads.runner.metrics import metrics, verify_events
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.vm.dax_evidence import validate_dax

with open("improvements/evidence/pairs.csv") as f:
    index = {r["case"]: r for r in csv.DictReader(f)}
for label in ("django-patr", "ruff-bpo"):
    graph = read_graph(Path("evaluation/workloads/graphs") / (label + ".json"))
    for arm in ("C", "M"):
        case = f"pairs/{label}/recorded-{arm}"
        raw = subprocess.check_output(["sudo", "-n", "/usr/bin/cat", Path(sys.argv[1]) / case / "result.json"])
        run = json.loads(raw)
        verify_events(graph, run)
        check_policy(run, arm)
        m = metrics(run)
        assert all(str(m[k]) == index[case][k] for k in ("run_id", "build", "graph", "wait", "cap_gib", "arm"))
        assert m["graph"] == graph["digest"] and not m["reclaim"]
        assert round(m["seconds"], 6) == float(index[case]["seconds"])
        events = run["events"]
        dax = validate_dax(events, run["backend"], fair=True)
        cuts = {e["branch_id"]: e["dax"]["capture"] for e in events if e["kind"] == "SNAPSHOT"}
        releases = [e["branch_id"] for e in events if e["kind"] == "RELEASE"]
        assert releases == [k for w in graph["waves"] for k in w["release"]]
        held, sizes = set(), []
        def bodies():
            return {tuple(s["identity"]): s["bytes"] for k in held for s in cuts[k]["sources"] if s["slot"]}
        for wave in graph["waves"]:
            held.update(p["save"] for p in wave["paths"] if p["save"])
            if wave["release"]:
                before = bodies()
                held.difference_update(wave["release"])
                sizes.append(round(sum(before[k] for k in before.keys() - bodies().keys()) / 2**20, 3))
        assert not held
        print(case, len(cuts), sum(c["compaction"] is not None for c in cuts.values()),
              dax["compact_copy_bytes"], round(m["seconds"], 2), sizes, hashlib.sha256(raw).hexdigest())
PY
~~~

| 图与组 | 原回执 SHA-256 |
| --- | --- |
| Django C | `d27724dcff07e39d3f8da8d4bcf58c018b8c5f55923a496e944e3508f3953135` |
| Django M | `57303fa1d09b5c21a54bdb6daa4d58fab681f808c0ba6b745743fa688157ce9a` |
| Ruff C | `8fa2515b4c02253774727595a71fc59f50db0098976cc94bf3f1a8ec7eabcca7` |
| Ruff M | `c0cbfbe0a71e563b773ebb0f08757b10356d2f1e24a95521f008300145306f5c` |
