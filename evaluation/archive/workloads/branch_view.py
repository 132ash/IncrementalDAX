"""Map guided sampling decisions to their actual sandbox segments for the HTML viewer."""
from collections import defaultdict
from html import escape

from evaluation.archive.workloads import branching
from evaluation.workloads.runner.events import check


def _choices(graph):
    """Each logical TOOL belongs to one segment, including shared TVCache prefixes."""
    policy, turns = graph["strategy"], graph["turns"]
    physical = defaultdict(list)
    for wave in graph["waves"]:
        for path in wave["paths"]:
            count = sum(op["kind"] == "TOOL" for op in path["ops"])
            for trace in path.get("traces", [path["id"]]):
                physical[trace].extend([path["id"]] * count)
    check(physical.keys() == turns.keys(), "unmapped logical trajectory")
    plan = branching.schedule(policy, comparison=graph.get("comparison", False))
    previous = {None: None}
    jobs, generation = next(plan), 0
    while jobs:
        for trace, parent, steps in jobs:
            previous[trace] = previous[parent]
            for node, step, turn in zip(physical[trace], steps, turns[trace], strict=True):
                yield trace, node, step, turn, previous[trace]
                previous[trace] = turn["arguments"]
        try:
            jobs = plan.send(branching.selection(policy, generation, jobs, turns))
        except StopIteration:
            break
        generation += 1


def _args(args):
    return " · ".join(f"{k}={v}" for k, v in sorted(args.items()))


def describe(graph):
    """Return one list of physical actions per node and one table of logical decisions."""
    task = graph["task"]
    code = task in ("django", "xarray")
    first, actions, rows, models = {}, defaultdict(list), [], set()
    requests = 0
    for trace, node, step, turn, previous in _choices(graph):
        args, meta = turn["arguments"], turn.get("inference")
        allowed = branching.options(task, step, previous)
        action = ("对照" if step.challenge else "求解" if step.kind == "solve" else
                  "检查" if code else "发布") + str(step.stage + 1)
        if meta:
            requests += 1
            models.add(meta["model"])
            source = "EPCC"
            if step.menu:
                source = "二选一"
            elif allowed:
                source = "限定算法" if len(allowed) == 1 and not code else "分组"
        else:
            source = "固定"
        scope = " / ".join(_args(x) if isinstance(x, dict) else x for x in allowed) if allowed else "—"
        cells = (trace, node, action, source, _args(args), turn.get("score", "—"),
                 meta["model"] if meta else "—", scope)
        rows.append("<tr>" + "".join(f"<td>{escape(str(x))}</td>" for x in cells) + "</tr>")
        if first.setdefault(node, trace) == trace:
            keys = sorted(args, key=lambda k: k != "family")
            if code and step.kind == "solve":
                keys = ("model", "index") if task == "django" else ("include", "filter")
            short = _args(args) if len(args) == 1 else " / ".join(str(args[k]) for k in keys)
            actions[node].append((f"{source} · {action}　{short}", turn.get("score")))
    details = (f'<p class="metrics">{escape(", ".join(sorted(models)))}　{requests} 次模型选择　'
               f'图预算占用 ${graph["estimated_usd"]:.6f}</p>'
               '<details><summary>展开全部逻辑动作、模型实选参数和过程分</summary><div class="plot"><table>'
               '<thead><tr><th>采样路径</th><th>回放节点</th><th>动作</th><th>引导</th>'
               '<th>执行参数</th><th>评分</th><th>响应模型</th><th>候选范围</th></tr></thead>'
               f'<tbody>{"".join(rows)}</tbody></table></div>'
               f'<small>冻结图 SHA-256　{escape(graph["digest"])}</small></details>')
    return actions, details


def summary(graph, q):
    if graph["strategy"] == "branch-tvcache":
        traces = graph["turns"]
        guidance = ("首步统一，第二步由模型二选一，第三步按组指定。第三阶段的对照试解排除首试算法或补丁。"
                    if graph.get("comparison") else "前两步统一，第三步按组指定。")
        policy = (f'{len(traces)} 条独立轨迹共 {sum(map(len, traces.values()))} 次逻辑工具调用。'
                  f'{guidance}离线合并动作与反馈相同的连续前缀，分叉后的相同行为各自执行。')
    elif graph["strategy"] == "branch-bpo":
        policy = "主干按预定切点保存，完成后从各切点分别恢复两个独立后继。"
    else:
        policy = "每代四路按过程分排序，最高分扩展两路，中间两路各继续一路，末位剪枝。同分按原路径顺序。"
    return (f'<p>{policy}</p><p>实际回放　{q["calls"]} 次工具调用　{q["scores"]} 次评分　'
            f'{q["saves"]} 次保存　{q["forks"]} 次恢复　深度 {q["depth"]}</p>')


def box(path, actions, children, x, y):
    name, parent = path["id"], path["parent"] or "无"
    decision = path.get("decision")
    status = "保存" if children else "终局"
    status = {"continue": "继续", "expand": "扩展", "prune": "剪枝"}.get(decision, status)
    if children:
        status += f" → {len(children)} 路"
    color = "#9b471b" if decision == "prune" else "#164f78" if children else "#067363"
    traces = path.get("traces", [])
    scope = f" · 共享 {len(traces)} 路" if len(traces) > 1 else f" · {traces[0]}" if traces else ""
    title = [f"{name} · 父快照 {parent} · {status}", *traces]
    title.extend(a if s is None else f"{a}　评分 {s}" for a, s in actions)
    header = f"{name}{scope} · {status}"
    body = [a for a, _ in actions]
    if traces and len(body) > 3:
        # A short prefix can leave the last publication and all three trials
        # in one leaf. Preserve the comparison on the card and all steps on hover.
        body = [a for a, score in actions if score is not None]
    elif len(body) > 3:
        body = [body[0], f"… 中间 {len(body)-2} 步 …", body[-1]]
    scores = [str(s) for _, s in actions if s is not None]
    if scores:
        body.append("评分 " + " → ".join(scores) if len(scores) < 3 else "末次评分 " + scores[-1])
    top = -10 + (4-len(body))*5
    lines = "".join(f'<text x="104" y="{i*16+top}">{escape(a)}</text>' for i, a in enumerate(body))
    return (f'<g transform="translate({x},{y})"><title>{escape(chr(10).join(title))}</title>'
            f'<rect y="-47" width="208" height="94" rx="6" fill="{color}"/>'
            f'<text x="104" y="-28" font-weight="600">{escape(header)}</text>{lines}</g>')
