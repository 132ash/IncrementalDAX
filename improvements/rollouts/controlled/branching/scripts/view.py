"""Build a self-contained, offline comparison from the published branching tables."""
import argparse
import csv
from pathlib import Path

from evaluation.archive.workloads import branch_view, view
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import AGENT_TASKS, EXPLORE_TASKS
from .matrix import COUNTS, METRICS, ROUNDS, STRATEGIES, compare, inventory

FIELDS = {
    "peak_gib": ("总内存峰值", "GiB", "整组 cgroup 生命周期内的 memory.peak。图内采样峰值在 runs.csv 中另列。"),
    "page_cache_sampled_peak_gib": ("页缓存峰值", "GiB", "宿主 file − shmem 的采样峰值，含文件支持的 RAM。与总内存峰值的时刻可能不同。"),
    "tool_mean_ms": ("工具均值", "ms", "仅计 TOOL 事件，不计评分和终验。"),
    "checkpoint_mean_ms": ("保存均值", "ms", "保存计完整 SNAPSHOT 事件。父虚机退出在 RETIRE 中单列，计入整图。"),
    "restore_mean_ms": ("恢复均值", "ms", "C/R 中的恢复时间覆盖完整 FORK 事件，后继的首次工具调用另计。"),
    "seconds": ("整图时延", "s", "从进入回放到资源释放并完成图校验，含评分和终验。并行工具耗时不能相加作为整图时间。"),
}
DETAILS = {
    "sampled_peak_gib": ("图内采样峰值", "GiB"),
    "avg_gib": ("总内存均值", "GiB"),
    "page_cache_avg_gib": ("页缓存均值", "GiB"),
    "tool_p95_ms": ("工具 p95", "ms"),
    "first_mean_ms": ("恢复至首次反馈均值", "ms"),
}
POLICIES = {"bpo": "BPO", "tvcache": "TVCache", "patr": "PaTR"}


def index(rows, *keys):
    result = {tuple(row[k] for k in keys): row for row in rows}
    check(len(result) == len(rows), f"duplicate rows for {keys}")
    return result


def read(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def reconcile(folder, name, bounds, *keys):
    """Accept only reported values consistent with six-place raw CSVs."""
    actual = index(read(folder, name), *keys)
    low, high = (index(rows, *keys) for rows in bounds)
    check(actual.keys() == low.keys() == high.keys(), f"incomplete {name}")
    for key, row in low.items():
        for field, a in row.items():
            raw = actual[key][field]
            b = high[key][field]
            if isinstance(a, float):
                check(min(a, b) - 5.01e-7 <= float(raw) <= max(a, b) + 5.01e-7, f"{key} changed {field}")
                actual[key][field] = float(raw)
            else:
                check(raw in (str(a), str(b)), f"{key} changed {field}")
    return actual


def bounds(runs, rounds, graphs):
    # I/S and its geometric mean are monotone. Move each arm half a decimal
    # unit in opposite directions to bound all ratios and both arm means.
    for half_unit in (-5e-7, 5e-7):
        bounded = []
        for row in runs:
            offset = half_unit if row["arm"] == "I" else -half_unit
            bounded.append(dict(row, **{k: row[k] + offset for k in METRICS}))
        yield compare(bounded, rounds, graphs)


def load(folder, graphs, rounds):
    samples = index(read(folder, "sampling"), "graph")
    check(set(samples) == {(k,) for k in graphs}, "sampling inventory differs")
    shapes = {}
    for name, graph in graphs.items():
        sample = samples[name,]
        q = shapes[name] = quality(graph)
        turns = [t for path in graph["turns"].values() for t in path]
        check(sample["digest"] == graph["digest"] and sample["sample_digest"] == graph["sample_digest"]
              and sample["models"] == graph["provider"]["model"]
              and int(sample["sample_tools"]) == len(turns) and int(sample["replay_tools"]) == q["calls"]
              and int(sample["fixed_tools"]) == sum("inference" not in t for t in turns)
              and all(sample[k] == str(q[k]) for k in ("frontier", "depth", "saves", "forks", "scores", "pruned")),
              f"{name} changed sampling or topology")

    runs = read(folder, "runs")
    for row in runs:
        name = row["graph"]
        check(name in graphs and row["digest"] == graphs[name]["digest"]
              and row["arm"] in ("S", "I") and row["round"] in rounds, f"{name} changed graph or pair")
        for field in METRICS:
            row[field] = float(row[field])
        for field in (*COUNTS, "ordinal", "position"):
            row[field] = int(row[field])
        q = shapes[name]
        check(row["page_cache_available"] == "1" and all(row[k] == "0" for k in ("oom", "oom_kill", "cap_hits"))
              and row["passed"] == row["ends"] > 0 and row["tool_count"] == q["calls"]
              and row["checkpoint_count"] == q["saves"] and row["restore_count"] == q["forks"]
              and row["scores"] == q["scores"], f"{name} counters differ")
    check(sorted(r["ordinal"] for r in runs) == list(range(1, len(runs)+1))
          and len({r["build"] for r in runs}) == 1, "run order or build mismatch")
    paired, grouped = zip(*bounds(runs, rounds, graphs))
    pairs = reconcile(folder, "pairs", paired, "round", "graph")
    summary = reconcile(folder, "summary", grouped, "group")
    for name in graphs:
        check(len({pairs[r, name]["first"] for r in rounds}) == len(rounds), f"{name} missing order reversal")
    return shapes, samples, index(runs, "round", "graph", "arm"), pairs, summary


def delta(pct):
    color = "down" if pct < 0 else "up" if pct > 0 else ""
    return f'<b class="{color}">{pct:+.2f}%</b>'


def overview(graphs, summary):
    tasks = [t for t in AGENT_TASKS if any(g["task"] == t for g in graphs.values())]
    buttons, panels = [], []
    for metric, (label, unit, note) in FIELDS.items():
        key = metric + "_pct"
        peak = max(abs(summary[g,][key]) for g in graphs) or 1
        buttons.append(f'<button data-metric="{metric}">{label} {delta(summary["all",][key])}</button>')
        rows = []
        for cohort, caption in (("six", "数据任务"), ("controls", "代码对照")):
            if (cohort,) not in summary:
                continue
            rows.append(f'<tr class="group"><th colspan="4">{caption}　{delta(summary[cohort,][key])}</th></tr>')
            for task in tasks:
                if (task in EXPLORE_TASKS) != (cohort == "six"):
                    continue
                cells = []
                for policy in STRATEGIES:
                    name = f"{task}-branch-{policy}"
                    row = summary[name,]
                    pct = row[key]
                    side = "right" if pct < 0 else "left"
                    width = 50 * abs(pct) / peak
                    cells.append(f'<td><button data-graph="{name}" aria-controls="{name}" '
                                 f'aria-label="{view.NAMES[task]} {POLICIES[policy]} {pct:+.2f}%">'
                                 f'<span>{row["S_"+metric]:.3f} → {row["I_"+metric]:.3f}</span>{delta(pct)}'
                                 f'<i><em style="{side}:50%;width:{width:.3f}%"></em></i></button></td>')
                rows.append(f'<tr><th>{view.NAMES[task]}</th>{"".join(cells)}</tr>')
        headings = "".join(f"<th>{POLICIES[p]}</th>" for p in STRATEGIES)
        panels.append(f'<section data-panel="{metric}" hidden><p>{note} 柱长共用 ±{peak:.2f}% 刻度，'
                      f'中心为零。点选单元格查看逐轮数据和运行图。</p><div class="plot">'
                      f'<table class="grid"><thead><tr><th>{label} · {unit}</th>{headings}</tr></thead>'
                      f'<tbody>{"".join(rows)}</tbody></table></div></section>')
    return f'<nav>{"".join(buttons)}</nav>{"".join(panels)}'


def article(graph, q, sample, runs, pairs, summary, rounds):
    name = graph["task"] + "-" + graph["strategy"]
    title = view.NAMES[graph["task"]] + " · " + POLICIES[graph["strategy"].removeprefix("branch-")]
    headings = ["<th>指标</th>"]
    for r in rounds:
        order = "S 先" if pairs[r, name]["first"] == "S" else "I 先"
        headings.extend([f"<th>{r.upper()} · S</th>", "<th>I</th>", f"<th>变化 · {order}</th>"])
    rows = []
    for key, (label, unit, *_) in (FIELDS | DETAILS).items():
        cells = [f"<th>{label} · {unit}</th>"]
        for r in rounds:
            cells.extend(f"<td>{runs[r, name, arm][key]:.6f}</td>" for arm in "SI")
            cells.append(f'<td>{delta(pairs[r, name][key+"_pct"])}</td>')
        cells.append(f'<td>{delta(summary[name,][key+"_pct"])}</td>')
        rows.append(f'<tr data-row="{key}">{"".join(cells)}</tr>')
    actions, details = branch_view.describe(graph)
    return (f'<article id="{name}" hidden><a href="#top">返回对比表 ↑</a><h2>{title}</h2>'
            f'<div class="plot"><table><thead><tr>{"".join(headings)}<th>配对汇总</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            f'<p>工具 p95 按每次整图回放的 TOOL 分布计算。恢复至首次反馈包含 FORK 和首个工具调用。</p>'
            f'<h3>搜索与回放</h3>'
            f'<p>采样时共 {int(sample["sample_tools"])} 次工具调用，其中 {int(sample["fixed_tools"])} 次由调度器固定。'
            f'每列是一波并发路径，连线表示从保存点恢复。悬停查看节点内的操作与分数。</p>'
            f'{branch_view.summary(graph, q)}{details}{view.diagram(graph, actions)}</article>')


STYLE = """
*{box-sizing:border-box}html{background:#f3f6f7;color:#193651;font:15px/1.55 system-ui,sans-serif}
body{max-width:1240px;margin:auto;padding:20px;font-variant-numeric:tabular-nums}
h1,h2,h3,p{margin:.35em 0}p,small{color:#486073}a,summary{color:#126098}a{float:right}
main,article{background:white;border:1px solid #dbe4e9;border-radius:14px;padding:18px;margin:14px 0}
nav{display:grid;grid-template-columns:repeat(6,1fr);gap:7px;margin:14px 0}
button{color:inherit;background:transparent;border:1px solid transparent;border-radius:7px;
 font:inherit;font-variant-numeric:tabular-nums;width:100%;cursor:pointer}
nav button{border-color:#d4dfe6;padding:8px}nav b{display:block;font-size:20px}
button:hover,button:focus-visible,button[aria-pressed=true]{border-color:#3679a4;background:#eff7ff}
.plot{overflow:auto}table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:14px;text-align:right}
td,th{padding:8px;border-bottom:1px solid #e1eaee}th:first-child,details table{text-align:left}
thead,.group,.focus{background:#edf3f6}.group th{font-size:13px;padding:5px 8px}
.grid th:not(:first-child){width:29%;text-align:center}.grid td{padding:2px}
.grid button{display:grid;grid-template-columns:1fr auto;text-align:left;padding:5px 12px}
.grid span{color:#476073}.grid b{margin-left:10px}.grid i{grid-column:1/-1}
.down{color:#006f63}.up{color:#a24517}
i,em{display:block;height:5px;border-radius:2px}i{position:relative;margin:4px 0;background:#e8edf0}
i:after{content:"";position:absolute;left:50%;top:-2px;border-left:1px solid #46637a;height:9px}
em{position:absolute;background:#567184}.down+i em{background:#078673}.up+i em{background:#cb692e}
details{overflow-wrap:anywhere;margin:10px 0}summary{cursor:pointer}
svg{display:block;text-anchor:middle;font:12px system-ui,sans-serif;fill:white;margin:auto}
@media(min-width:1000px){svg{max-width:100%;height:auto}}
@media(max-width:900px){nav{grid-template-columns:repeat(3,1fr)}body,main,article{padding:10px}
 .grid b{margin:0}.grid button{grid-template-columns:1fr;text-align:center}.grid span{font-size:12px}}
"""
SCRIPT = """
const all = selector => document.querySelectorAll(selector);
function metric(key) {
  all('[data-metric]').forEach(b => b.setAttribute('aria-pressed', b.dataset.metric === key));
  all('[data-panel]').forEach(p => p.hidden = p.dataset.panel !== key);
  all('[data-row]').forEach(r => r.classList.toggle('focus', r.dataset.row === key));
}
function selectGraph(id) {
  all('[data-graph]').forEach(b => b.setAttribute('aria-pressed', b.dataset.graph === id));
  all('article').forEach(a => a.hidden = a.id !== id);
}
all('[data-metric]').forEach(b => b.onclick = () => metric(b.dataset.metric));
all('[data-graph]').forEach(b => b.onclick = () => {
  selectGraph(b.dataset.graph);
  document.getElementById(b.dataset.graph).scrollIntoView();
});
metric(document.querySelector('[data-metric]').dataset.metric);
selectGraph(document.querySelector('[data-graph]').dataset.graph);
"""


def render(folder, target, graphs, rounds=ROUNDS):
    shapes, samples, runs, pairs, summary = load(folder, graphs, rounds)
    model, = {g["provider"]["model"] for g in graphs.values()}
    cards = [article(g, shapes[k], samples[k,], runs, pairs, summary, rounds) for k, g in graphs.items()]
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IDAX · 多分支沙箱配对回放</title><style>{STYLE}</style>
<body id="top"><h1>IDAX 与 TrEnv-X · 多分支沙箱</h1>
<p>EPCC {model}　{len(graphs)} 张冻结图　{len(rounds)} 轮　{len(pairs)} 对　每 VM 1 vCPU / 4 GiB　每组上限 12 GiB</p>
<main><h2>同图配对比较</h2>
<p>每格从 TrEnv-X 同栈基础镜像共享代理 S 到 IDAX I。变化为 100 × (I / S − 1)，
<b class="down">负值表示下降</b>，<b class="up">正值表示上升</b>。
指标按钮显示所有配对的汇总变化。每对等权，原值与比值均按几何平均汇总。</p>
{overview(graphs, summary)}
<details open><summary>实验口径与限制</summary>
<p>两系统重放同一张图，交换先后顺序。镜像提前制备，每组独立检查冷态。
整图排除模型等待、离线编图、制备与组前检查。各策略工作量不同，跨策略耗时不可直接归因于调度。</p>
<p>研究者指定工具模板、分叉规则和首次探索子集。EPCC 在真实 VM 反馈上选择参数。
“限定算法”指模型仅选数值，“分组”指模型在子集中选择。终验核对产物与反馈，代码任务可能仍有行为用例失败。</p>
<p>TVCache 混合统一起步、分组引导与模型决策。每条轨迹都独立完成后才离线合并确定性前缀。
共享量包含引导步骤，不能推断自由探索的重复率或在线命中率。本机少量轮次仅描述观测差异。</p></details></main>
{"".join(cards)}<script>{SCRIPT}</script></body></html>"""
    with target.open("x", encoding="utf-8") as stream:
        stream.write(html)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--branch-gpt", action="store_true", help="use the separately frozen GPT branch graphs")
    args = parser.parse_args()
    render(args.results, args.output, inventory(args.branch_gpt))
