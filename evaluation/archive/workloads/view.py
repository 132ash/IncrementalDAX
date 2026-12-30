"""Render the frozen graph inventory as a self-contained, read-only HTML viewer."""
import argparse
from collections import defaultdict
from html import escape
from pathlib import Path

from evaluation.archive.workloads import branch_view
from evaluation.workloads.common.sampling.agent_provider import BRANCH_MODEL, DEFAULT_MODEL
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import (
    AGENT_CAPS,
    AGENT_DIR,
    BRANCH_CAPS,
    BRANCH_DIR,
    BRANCH_GPT_DIR,
    CAPS,
    EXPLORATION,
    EXPLORE_CAPS,
    GRAPHS,
)
from evaluation.workloads.runner.run import check_inputs

NAMES = {"django": "Django", "xarray": "Xarray", "ruff": "Ruff",
         "sqlite": "SQLite", "c4": "C4", "hf": "DistilBERT",
         "tokens": "SFT 检索", "retail": "Retail", "maven": "Maven"}
LABELS = {"bpo": "BPO", "tvcache": "TVCache", "patr": "PATR", "patr-long": "PATR Long"}
OBJECTIVES = {
    "c4": "按验证集分片上限平衡两个读者的交付量",
    "sqlite": "调整先验强度，比较下一赛季的赛果预测",
    "hf": "调整 INT8 裁剪参数，降低投影权重的重建误差",
    "tokens": "按参考答案查询累计索引，校准文本重合阈值",
    "retail": "从表头样本推断非空约束，在留出行上验证",
    "maven": "为小文件选择打包上限，权衡请求数与重传成本",
    "django": "检查索引操作的实现，探索如何安全抵消索引的添加与删除",
    "xarray": "检查索引重置逻辑，修复坐标和数据变量的归属",
}


def _arguments(path):
    return " · ".join(f"{k}={v}" for k, v in sorted(path["arguments"].items()))


def _agent_details(graph):
    """Show accepted decisions separately from graph-wide charges and reservations."""
    check(graph.get("origin") == "epcc-tools", "expected EPCC tool graph")
    paths = [p for w in graph["waves"] for p in w["paths"]]
    rows, models, choices = [], set(), defaultdict(set)
    cost = 0.
    for path in paths:
        meta = path.get("inference") or {}
        check(isinstance(path.get("arguments"), dict) and path["arguments"] and isinstance(meta, dict)
              and isinstance(meta.get("model"), str) and meta["model"].strip(),
              "missing model or tool arguments")
        models.add(meta["model"])
        args = _arguments(path)
        if not path["id"].startswith("cut"):
            choices[path["id"].split("p")[0]].add(args)
        cost += meta["cost_usd"]
        cells = [path["id"], path["parent"] or "—", args, meta["model"],
                 f'{meta["prompt_tokens"]:,} / {meta["completion_tokens"]:,}',
                 f'{meta["observed_wait_ns"]/1e9:.3f}', f'${meta["cost_usd"]:.7f}', path.get("rank", "—")]
        rows.append("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in cells) + "</tr>")
    distinct = sum(len(args) > 1 for args in choices.values())
    return (f'<p class="metrics">{escape(", ".join(sorted(models)))}　{len(paths)} 次决策　'
            f'{distinct}/{len(choices)} 组候选参数不同　决策估费 ${cost:.6f}　'
            f'图预算占用 ${graph["estimated_usd"]:.6f}</p>'
            f'<details><summary>查看每次模型选择、用量与评分</summary><div class="plot"><table>'
            '<thead><tr><th>路径</th><th>父快照</th><th>工具参数</th><th>响应模型</th>'
            '<th>输入 / 输出 token</th><th>等待秒数</th><th>估费</th><th>评分</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            f'<small>冻结图 SHA-256　{escape(graph["digest"])}</small></details>')


def diagram(graph, actions=None):
    """Keep siblings together vertically. Columns are actual waves, including cache batches."""
    agent = graph["strategy"].startswith("agent-")
    branch = graph["strategy"].startswith("branch-")
    if branch and actions is None:
        actions, _ = branch_view.describe(graph)
    step, origin, column = (104, 82, 232) if branch else (62, 62, 146) if agent else (46, 54, 146)
    children = defaultdict(list)
    nodes, columns = {}, {}
    for i, wave in enumerate(graph["waves"]):
        for path in wave["paths"]:
            name = path["id"]
            children[path["parent"]].append(name)
            nodes[name] = path
            columns[name] = i
    rows, cursor = {}, 0

    def place(name):
        nonlocal cursor
        if children[name]:
            for child in children[name]:
                place(child)
            rows[name] = (rows[children[name][0]] + rows[children[name][-1]]) / 2
        else:
            rows[name] = cursor
            cursor += 1

    for root in children[None]:
        place(root)
    width, height = column * len(graph["waves"]), step * cursor + 36
    lines, boxes = [], []
    for i, wave in enumerate(graph["waves"]):
        x = i * column + column // 2
        label = f'波 {i + 1}'
        if "batch" in wave:
            label += f' · 批 {wave["batch"] + 1}'
        boxes.append(f'<text x="{x}" y="18" fill="#53667b">{label}</text>')
    for name, path in nodes.items():
        x, y = columns[name] * column + 12, rows[name] * step + origin
        if path["parent"]:
            parent = path["parent"]
            px, py = (columns[parent] + 1) * column - 12, rows[parent] * step + origin
            lines.append(f'<path d="M{px} {py} H{px+10} V{y} H{x}"/>')
        if branch:
            boxes.append(branch_view.box(path, actions[name], children[name], x, y))
            continue
        ops = path["ops"]
        verify = next((o["status"] for o in ops if o["kind"] == "VERIFY"), None)
        state = ("保存" if path["save"] else "diff" if verify is None else
                 "通过" if verify == 0 else "未过")
        color = {"保存": "#164f78", "diff": "#485775", "通过": "#067363", "未过": "#9b471b"}[state]
        action = ("选中 · " if graph["waves"][columns[name]].get("selected") == name else
                  "剪枝 · " if path.get("decision") == "prune" else
                  "服务失败 · " if path.get("terminal") == "provider_failure" else "")
        info = f'{action}{sum(o["kind"] == "TOOL" for o in ops)} 工具 · {state}'
        detail = [f'路径 {name}', f'父快照 {path["parent"] or "无"}',
                  f'命中 {sum(bool(t["hit"]) for t in path.get("cached_turns", []))}',
                  f'评分 {path.get("rank", path.get("score", "无"))}',
                  f'终止记录 {path.get("terminal", "无")}']
        title = name
        if agent or graph["strategy"].startswith("explore-"):
            if name.startswith("cut"):
                role = "检查" if graph["task"] in ("django", "xarray") else "发布"
                title = f'{role} {int(name[3:]) + 1}'
            else:
                stage, option = map(int, name[1:].split("p"))
                title = f'版本 {stage + 1} · 方案 {"AB"[option]}'
        if agent:
            meta = path["inference"]
            detail += [_arguments(path), meta["model"], f'{meta["observed_wait_ns"]/1e9:.3f} 秒',
                       f'${meta["cost_usd"]:.7f}']
            # Keep the two patch parameters in semantic order, even for sorted JSON.
            args = path["arguments"]
            fields = ("model", "index") if "model" in args else ("include", "filter")
            short = _arguments(path) if len(args) == 1 else " / ".join(args[k] for k in fields)
            status = "核对" if state == "通过" else state
            boxes.append(f'<g transform="translate({x},{y})"><title>{escape(" / ".join(detail))}</title>'
                         f'<rect y="-27" width="122" height="54" rx="6" fill="{color}"/>'
                         f'<text x="61" y="-11" font-weight="600">{escape(title)}</text>'
                         f'<text x="61" y="4" font-size="11">{escape(short)}</text>'
                         f'<text x="61" y="19" font-size="11">{action}{status}</text></g>')
            continue
        boxes.append(f'<g transform="translate({x},{y})"><title>{escape(" / ".join(detail))}</title>'
                     f'<rect y="-19" width="122" height="38" rx="6" fill="{color}"/>'
                     f'<text x="61" y="-3" font-weight="600">{escape(title)}</text>'
                     f'<text x="61" y="12" font-size="11">{info}</text></g>')
    return (f'<div class="plot"><svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{graph["task"]} {graph["strategy"]}">'
            f'<g fill="none" stroke="#859aac" stroke-width="1.5">{"".join(lines)}</g>'
            f'{"".join(boxes)}</svg></div>')


def render(target, legacy=False, agent=False, branch=False, branch_gpt=False):
    check(sum((legacy, agent, branch, branch_gpt)) <= 1, "select only one graph inventory")
    directory, caps = (GRAPHS, CAPS) if legacy else (EXPLORATION, EXPLORE_CAPS)
    if agent:
        directory, caps = AGENT_DIR, AGENT_CAPS
    branch = branch or branch_gpt
    if branch:
        directory, caps = BRANCH_GPT_DIR if branch_gpt else BRANCH_DIR, BRANCH_CAPS
        inventory = check_inputs(directory, caps, model=DEFAULT_MODEL if branch_gpt else BRANCH_MODEL)
    else:
        inventory = check_inputs(directory, caps)
    pages = defaultdict(list)
    for name, graph in inventory.items():
        q = quality(graph)
        strategy = graph["strategy"]
        label = LABELS[strategy if legacy else strategy.split("-", 1)[1]]
        if branch:
            actions, details = branch_view.describe(graph)
            summary = branch_view.summary(graph, q)
        else:
            actions = None
            details = _agent_details(graph) if agent else ""
            summary = (f'<p>{q["calls"]} 次工具调用　{q["saves"]} 次保存　{q["forks"]} 次恢复　'
                       f'{q["cache_hits"]} 次缓存命中　{q["scores"]} 次评分　深度 {q["depth"]}</p>')
        pages[graph["task"]].append(
            f'<article><h2>{label} <small>{name} · {caps[name]} GiB</small></h2>'
            f'{summary}{details}{diagram(graph, actions)}</article>')
    with target.open("x", encoding="utf-8") as stream:
        stream.write("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IDAX · Rollout 运行图</title><style>
body{font:15px/1.6 system-ui,sans-serif;color:#142f46;background:#f1f5f8;max-width:1210px;margin:auto;padding:2vw}
h1,h2,p{margin:6px 0}small,p{color:#445d72;font-size:14px;font-weight:400}
article{background:white;border:1px solid #dae3ea;border-radius:12px;padding:16px;margin:14px 0}
.plot{overflow:auto}svg{display:block;text-anchor:middle;font:12px system-ui,sans-serif;fill:white}
@media(min-width:980px){svg{max-width:100%;height:auto}}
input{position:absolute;opacity:0;width:1px;height:1px}input:focus-visible+label{outline:3px solid #1682bd}
section{display:none}label{cursor:pointer;display:inline-block;padding:6px 14px;margin:10px 2px 0;border-radius:6px}
input:checked+label{background:#123e62;color:white}input:checked+label+section{display:block}
main{display:flex;flex-wrap:wrap}section{order:1;width:100%;min-width:0}
details{margin:8px 0 16px;overflow-wrap:anywhere}summary{color:#164f78;cursor:pointer;font-size:14px}
.metrics{color:#174f67;font-weight:600}table{width:100%;font-size:13px;border-collapse:collapse;white-space:nowrap}
th,td{text-align:right;padding:6px 10px;border-bottom:1px solid #dce7ed;font-variant-numeric:tabular-nums}
th{background:#eef4f8}th:nth-child(-n+4),td:nth-child(-n+4){text-align:left}
</style><h1>IDAX · Rollout 运行图</h1>
<p>每列是一波并发路径，折线表示从保存点恢复。""")
        if not branch:
            stream.write("悬停查看父快照、命中与评分。")
        if legacy:
            stream.write("“未过”指候选未通过终验。Xarray 终态只核对 diff。")
        elif branch:
            model = DEFAULT_MODEL if branch_gpt else BRANCH_MODEL
            stream.write(f"本批模型为 EPCC {escape(model)}。")
            stream.write("悬停查看父快照、操作与过程分。固定步骤由调度器指定。二选一与分组时 EPCC 在候选子集中选择，"
                         "限定算法时 EPCC 只选数值。标为 EPCC 的步骤使用完整选项。"
                         "终局表示完成核验，代码任务可能仍有行为用例失败。预算含先前尝试与未结算预留。")
        elif agent:
            stream.write("EPCC 模型按固定调度选择工具参数，A/B 表示两次采样，参数可能相同。"
                         "“核对”表示验证命令成功，代码任务可能仍有行为用例失败。</p>"
                         "<p>等待仅指采样时模型请求耗时。决策估费只计图上保留的响应，"
                         "图预算占用另含先前尝试与未结算预留，均为客户端估算。")
        else:
            stream.write("每题发布四个版本，每个版本探索两种方案。PATR 将本代选中的方案带入下一代。")
        stream.write("</p><main>")
        for i, (task, cards) in enumerate(pages.items()):
            checked = " checked" if i == 0 else ""
            objective = OBJECTIVES.get(task)
            if branch and task == "retail":
                objective = "从不同抽样窗口推断非空约束，在相同留出行上验证"
            goal = "" if legacy else f'<h2>{NAMES[task]} · {objective}</h2>'
            stream.write(f'<input type="radio" name="task" id="{task}"{checked}>'
                         f'<label for="{task}">{NAMES[task]}</label><section>{goal}{"".join(cards)}</section>')
        stream.write("</main></html>\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--legacy", action="store_true", help="show the original six tasks")
    mode.add_argument("--agent", action="store_true", help="show EPCC decisions on eight tasks")
    mode.add_argument("--branch", action="store_true", help="show guided EPCC searches and offline TVCache")
    mode.add_argument("--branch-gpt", action="store_true", help="show the separate GPT multibranch samples")
    args = parser.parse_args()
    render(args.output, args.legacy, args.agent, args.branch, args.branch_gpt)
