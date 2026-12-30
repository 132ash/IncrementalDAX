"""Render a public, self-contained tree from an approved Maven prefix control."""
import argparse
from dataclasses import dataclass
from pathlib import Path

from evaluation.workloads.tasks.maven import deep, maven_prefix
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.run import read_graph


# Public labels for the optional blocks of the pinned t4 projection.
CHOICES = ("POM 摘要", "插件检查", "原型试跑")
MILESTONES = ("准备依赖与 JDK", "编译并核对产物", "尝试打包并排查服务发现", "交付并检查日志脚本")


@dataclass(frozen=True)
class Segment:
    """The renderer receives only counts and locally assigned integer labels."""
    number: int
    parent: int
    wave: int
    paths: int
    start: int
    tools: int
    failures: int
    modules: int
    source_steps: tuple[int, ...] = ()

    @property
    def depth(self):
        return self.start + self.tools

    def stages(self):
        if self.source_steps:
            first, last = self.source_steps[0], self.source_steps[-1]
            steps = str(first) if first == last else f"{first}–{last}"
            return (f"v5 第 {steps} 步", MILESTONES[self.wave - 1])
        stages = ("解包仓库", f"检查 {self.modules} 个模块", "安装 JDK", "完成准备", "原有后续操作")
        return stages[min(self.start, 4):min(self.depth, 5)]

    @property
    def title(self):
        if self.source_steps:
            if self.wave == 1:
                return MILESTONES[0]
            choice = self.wave - 2
            kept = deep.CHOICES[choice][0] in self.source_steps
            return ("保留" if kept else "跳过") + CHOICES[choice]
        stages = self.stages()
        if not stages:
            return "终验"
        if len(stages) == 1:
            return stages[0]
        return stages[0] + (" 与后续操作" if self.depth > 4 else " 并完成准备")


def summary(base):
    tv, _, _ = approved(base, scope="maven")
    graph = read_graph(tv)
    profile = graph.get("control", {}).get("profile")
    check(profile in (maven_prefix.PROFILE, deep.PROFILE), "expected the Maven module tree or deep projection")
    baseline = maven_prefix.original(graph)
    roots = baseline["waves"][0]["paths"]
    check(len(baseline["waves"]) == 1 and len(roots) == 8, "expected the original eight independent roots")
    if profile == deep.PROFILE:
        check([p["traces"] for p in roots] == [[f"t{i}"] for i in range(8)], "unexpected t4 source order")
    original = [sum(o["kind"] == "TOOL" for o in p["ops"]) for p in roots]
    nodes = {}
    for wave, row in enumerate(graph["waves"], 1):
        for path in row["paths"]:
            parent = nodes.get(path["parent"])
            depth = parent.depth if parent else 0
            tools = [o for o in path["ops"] if o["kind"] == "TOOL"]
            steps = ()
            if profile == deep.PROFILE:
                # Depth counts tools actually executed. The v5 step numbers still
                # include investigations skipped by this segment or its ancestors.
                spans = {tuple(deep.steps(name)[depth:depth + len(tools)]) for name in path["traces"]}
                check(len(spans) == 1, "inconsistent t4 prefix")
                steps, = spans
                check(steps and steps == tuple(range(steps[0], steps[-1] + 1)), "non-contiguous t4 segment")
            modules = tools[0]["command"].count("test -s ") if not steps and depth == 1 else 0
            nodes[path["id"]] = Segment(len(nodes)+1, parent.number if parent else 0, wave,
                                        len(path["traces"]), depth, len(tools),
                                        sum(o["status"] != 0 for o in tools), modules, steps)
    return original, list(nodes.values())


def _tree(nodes, children):
    """Give each terminal segment a row. Center each checkpoint over its own subtree."""
    levels = max(n.wave for n in nodes)
    width, step, pitch = 236, 292, 72
    coords, leaves = {}, []

    def place(n):
        if children[n.number]:
            ys = [place(c) for c in children[n.number]]
            y = (ys[0] + ys[-1]) // 2
        else:
            y = 78 + pitch * len(leaves)
            leaves.append(n)
        coords[n.number] = (12 + (n.wave-1)*step, y)
        return y

    for n in nodes:
        if not n.parent:
            place(n)
    w, h = 24 + (levels-1)*step + width, 44 + len(leaves)*pitch
    out = [f'<svg viewBox="0 0 {w} {h}" role="group" aria-label="按实际父子关系排列的回放树">']
    for wave in range(1, levels+1):
        x = 12 + (wave-1)*step
        count = sum(n.wave == wave for n in nodes)
        out.append(f'<text x="{x+width//2}" y="25" text-anchor="middle" class="heading">'
                   f'第 {wave} 波  ·  {count} 个节点</text>')
    for n in nodes:
        if n.parent:
            x, y = coords[n.number]
            u, v = coords[n.parent]
            mid = (x + u + width) // 2
            out.append(f'<path data-to="{n.number}" d="M{u+width} {v} C{mid} {v} {mid} {y} {x} {y}"/>')
    for n in nodes:
        x, y = coords[n.number]
        count = len(children[n.number])
        style = ("root" if not n.parent else "fork") if count else "end"
        line = (f"深度 {n.depth}  ·  {count} 个子节点" if count else f"本段 {n.tools} 次工具  ·  终验")
        if n.source_steps and not count:
            line = f"深度 {n.depth}  ·  本段 {n.tools} 次工具  ·  终验"
        out.append(f'<a href="#node-{n.number}" class="point {style}" data-node="{n.number}" '
                   f'aria-label="节点 {n.number}，{n.title}，{n.paths} 路，{line}">'
                   f'<g transform="translate({x} {y-29})"><rect x="0" y="0" width="{width}" height="58" rx="10"/>'
                   f'<text x="11" y="24" class="num">{n.number:02}</text>'
                   f'<text x="40" y="24" class="title">{n.title}</text>'
                   f'<text x="{width-12}" y="24" text-anchor="end" class="readers">{n.paths} 路</text>'
                   f'<text x="40" y="45" class="small">{line}</text></g></a>')
    return "".join(out) + "</svg>"


def _detail(n, children):
    def link(number):
        return f'<a href="#node-{number}">{number:02}</a>'
    parent = link(n.parent) if n.parent else "起点"
    following = "、".join(link(c.number) for c in children) or "终点"
    stages = " → ".join(n.stages() + (() if children else ("终验",)))
    return (f'<details id="node-{n.number}" data-parent="{n.parent}" open>'
            f'<summary><b>{n.number:02}　{n.title}</b><span>{n.paths} 路</span>'
            f'<span>本段 {n.tools} 次工具</span><span>累计深度 {n.depth}</span></summary>'
            f'<div class="more"><span>{stages}</span><span>父节点 {parent}　子节点 {following}</span>'
            f'<span>非零退出 {n.failures} 次</span></div></details>')


def render(base):
    original, nodes = summary(base)
    projection = bool(nodes[0].source_steps)
    children = {n.number: [c for c in nodes if c.parent == n.number] for n in nodes}
    depths = sorted({n.depth for n in nodes if children[n.number]})
    logical = sum(n.paths * n.tools for n in nodes)
    physical = sum(n.tools for n in nodes)
    saves = sum(bool(branch) for branch in children.values())
    restores = sum(n.parent != 0 for n in nodes)
    title = "Maven 八路构建的共享前缀树"
    intro = "八路先共用依赖仓库，再按构建模块分组。同组内安装路径相同的两路还能共用 JDK。"
    note = "受控验证把开头的检查与准备调整为仓库解包、模块检查、JDK 安装和准备收尾，保留原有后续操作。"
    depth_label = ("分叉深度", "、".join(map(str, depths)), f"保存 {saves} 次，恢复 {restores} 次")
    if projection:
        title = "Maven 从环境准备到日志验证的三轮分叉"
        intro = ("从原始八路中选取 t4 一路，沿用 v5 的准备步骤。环境就绪、编译后、交付前各有一次选择，"
                 "组合成八条受控路径。所有路径都保留构建尝试、非零退出、脚本交付和终验。")
        note = (f"高亮的 t4 原有 {original[int(deep.DONOR[1:])]} 次工具操作。按 v5 调整准备步骤后，全保留路径有 "
                f"{max(n.depth for n in nodes)} 次工具操作。其余七个原始起点仅作来源对照。")
        depth_label = ("保存点", saves, f"恢复 {restores} 次，共 {len(nodes)} 个节点")
    stats = (("原始采样工具数", sum(original), "8 个独立起点"),
             ("受控验证工具数", logical, "8 路分别执行"),
             ("折叠后回放工具数", physical, f"合并 {logical-physical} 次重复动作"),
             depth_label)
    metrics = "".join(f'<div><span>{label}</span><strong>{value}</strong>{note}</div>'
                      for label, value, note in stats)
    details = "".join(_detail(n, children[n.number]) for n in nodes)
    tracks = []
    for i, count in enumerate(original):
        label = f"t{i}" if projection else f"{i+1:02}"
        style = ' class="donor"' if label == deep.DONOR else ""
        tracks.append(f'<div{style}><b>{label}</b><i style="width:{100*count/max(original):.2f}%"></i>{count}</div>')
    guide = ""
    if projection:
        by_wave = ["、".join(map(str, sorted(n.depth for n in nodes if n.wave == wave and children[n.number])))
                   for wave in range(1, len(deep.CHOICES) + 1)]
        guide = ('<p class="note"><b>v5 的 t4 步号</b>　① 第 5 步提取 POM 摘要　'
                 "② 第 21 步检查构建插件　③ 第 31 步试跑日志原型。各步可保留或跳过。<br>"
                 f"<b>各轮切点深度</b>　{'　→　'.join(by_wave)}。跳过的步骤不计入深度。</p>")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'">
<title>{title}</title><style>{STYLE}</style></head>
<body><main>
<header><div><small>TVCache　/　受控回放{f'　/　{deep.PROFILE}' if projection else ''}</small><h1>{title}</h1></div>
<button id="print">打印或保存为 PDF</button></header>
<p>{intro}</p>
<section class="stats">{metrics}</section>
{guide}
<div class="caption"><b>从左向右读图</b><span>深色节点保存状态，浅色节点执行到终验。选择节点可查看详情。</span>
<button id="reset">显示全树</button></div>
<div class="tree">{_tree(nodes, children)}</div>
<p class="note">节点对应一段连续执行。路数表示经过该段的逻辑路径数，子节点数按实际恢复关系计算。
深度从起点累计工具动作，另行执行的产物检查和终验不计入动作数。</p>
<section class="report"><h2>原始采样的八个起点</h2>
<p>每条横线代表一个独立起点，末尾数字是该路的工具动作数。原始八路没有可折叠的共同前缀。</p>
<div class="tracks">{''.join(tracks)}</div>
<p class="note">{note}
合并数只比较受控八路独立执行与精确折叠后的工具数。耗时和内存需要另行测量。</p>
<div class="caption"><h2>节点明细</h2><button id="all">展开全部</button></div>
<p>节点按波次重新编号。点击父子编号可以跳转。非零退出指工具返回非零状态，最终交付由终验判定。</p>
{details}</section></main><script>{SCRIPT}</script></body></html>"""


def write(base, output):
    html = render(base)
    with output.open("x", encoding="utf-8") as out:
        out.write(html)


STYLE = """
:root {--ink:#183b43;--muted:#50676e;--teal:#00665d;--rule:#cddedc;--paper:#fffefa;
  font:16px/1.6 "Noto Sans CJK SC","PingFang SC","Microsoft YaHei",sans-serif;
  color:var(--ink);background:#f2f5f3;font-variant-numeric:tabular-nums}
* {box-sizing:border-box}
body {margin:0}
main {max-width:1220px;margin:24px auto;padding:32px 40px;background:var(--paper);
  border:1px solid var(--rule);border-top:5px solid var(--teal);border-radius:14px}
header,.caption {display:flex;align-items:center;justify-content:space-between;gap:12px}
small {color:var(--teal);font-weight:bold;letter-spacing:2px}
h1,h2 {margin:0;line-height:1.35}
h1 {font-size:clamp(24px,3vw,34px)}
h2 {font-size:21px}
p {margin:8px 0 16px;color:var(--muted)}
.note,.caption {font-size:14px}
button {display:none;border:1px solid #abc6c3;border-radius:6px;background:#fff;color:var(--teal);
  padding:6px 12px;font:inherit;font-size:14px;cursor:pointer;white-space:nowrap}
.js button {display:block}
button:hover,button:focus-visible {background:#ddf2ed}
.stats,.tracks {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.stats {margin:22px 0 18px}
.stats div {padding:13px 18px;background:#eff3f2;border-radius:9px;font-size:14px;color:var(--muted)}
.stats div:nth-child(3) {background:#d8f1e7;color:#075e53}
.stats strong {display:block;font-size:31px;line-height:1.25;margin:4px 0;color:var(--ink)}
.stats span {font-size:15px;font-weight:bold}
.caption {margin-top:18px}
.caption span {color:var(--muted);margin-right:auto}
.tree {overflow:auto;border-top:1px solid var(--rule);border-bottom:1px solid var(--rule);margin-top:10px}
svg {display:block;width:100%;min-width:945px}
svg text {font-size:15px;fill:var(--ink)}
svg .heading {font-size:14px;font-weight:600;fill:var(--muted)}
svg path {fill:none;stroke:#79a7a7;stroke-width:2.3}
.point {cursor:pointer}
.point rect {fill:#f3f7f6;stroke:#bad1cf}
.point .num {font:bold 14px monospace;fill:#477871}
.point .title {font-weight:bold}
.point .small {font-size:13px;fill:var(--muted)}
.point .readers {font-size:14px;fill:#126b66;font-weight:bold}
.fork rect {fill:#11675e;stroke:#11675e}
.root rect {fill:#153c50;stroke:#153c50}
.fork text,.root text {fill:white!important}
.fork .num,.root .num {opacity:.8}
.point:hover rect,.point:focus rect,.point.current rect {stroke:#d57c27;stroke-width:3}
.muted {opacity:.22}
.muted:hover,.muted:focus {opacity:1}
.report {margin-top:30px}
.tracks {gap:8px 24px;margin:18px 0}
.tracks div {display:grid;grid-template-columns:25px 1fr 30px;align-items:center;text-align:right;font-size:14px}
.tracks b {text-align:left;color:var(--muted);font-family:monospace}
.tracks i {height:7px;border-radius:4px;background:#75999e}
.tracks .donor b,.tracks .donor {color:var(--teal);font-weight:bold}
.tracks .donor i {background:var(--teal);height:11px}
details {border-top:1px solid var(--rule);scroll-margin:12px}
details[open] {background:#f2f8f5}
summary,.more {display:grid;align-items:center;gap:6px;padding:10px 14px}
summary {grid-template-columns:2fr .6fr 1fr 1fr 18px;cursor:pointer}
summary::after {content:"＋";font-weight:bold;text-align:center}
summary::-webkit-details-marker {display:none}
details[open] summary::after {content:"−"}
.more {grid-template-columns:1.3fr 1.5fr 1fr;padding-top:0;color:var(--muted);font-size:14px}
.more a {color:var(--teal);font-weight:bold}
@media (max-width:760px) {
  main {padding:16px;margin:0;border-radius:0}
  .stats,.tracks {grid-template-columns:repeat(2,minmax(0,1fr))}
  .stats div {padding:10px}
  .stats strong {font-size:24px}
  header,.caption {flex-wrap:wrap}
  summary {grid-template-columns:1.6fr 1fr;font-size:14px}
  summary::after {grid-area:1 / 2 / 2 / 3;justify-self:end}
  summary span:first-of-type {grid-area:1 / 2 / 2 / 3}
  .more {grid-template-columns:1fr}
}
@page {size:A4 landscape;margin:10mm}
@media print {
  :root {font-size:12px;background:white;print-color-adjust:exact;-webkit-print-color-adjust:exact}
  main {margin:0 auto;padding:0;border:0;background:white}
  .js button,button,summary::after {display:none}
  h1 {font-size:22px}
  h2 {font-size:17px}
  .stats,.tracks {grid-template-columns:repeat(4,1fr);margin:8px 0}
  .stats div {font-size:11px;padding:5px 10px}
  .stats strong {font-size:18px;margin:0}
  .stats span,.caption,.note,.tracks div {font-size:12px}
  .caption,p,.tree {margin:4px 0}
  svg {margin:auto;min-width:0;max-height:124mm}
  .tree {overflow:visible}
  .muted {opacity:1}
  .report {break-before:page;margin:0}
  details {break-inside:avoid}
  summary,.more {font-size:11px;line-height:1.3;padding:3px 10px}
}
"""


SCRIPT = """
document.documentElement.classList.add('js');
const find = q => document.querySelector(q);
const cards = Array.from(document.querySelectorAll('details'));
const points = Array.from(document.querySelectorAll('.point'));
const links = Array.from(document.querySelectorAll('path[data-to]'));
const card = n => document.getElementById('node-' + n);
function ancestor(a, b) {
  while (b !== '0') {
    if (a === b) return true;
    b = card(b).dataset.parent;
  }
  return false;
}
function focusTree(n) {
  const dim = i => n && !ancestor(i,n) && !ancestor(n,i);
  points.forEach(p => {
    p.classList.toggle('muted', !!dim(p.dataset.node));
    p.classList.toggle('current', p.dataset.node === n);
  });
  links.forEach(p => p.classList.toggle('muted', !!dim(p.dataset.to)));
}
cards.forEach(c => {
  c.open = false;
  c.querySelector('summary').addEventListener('click', () => focusTree(c.open ? null : c.id.slice(5)));
});
document.querySelectorAll('a[href^="#node-"]').forEach(a => a.addEventListener('click', e => {
  e.preventDefault();
  const id = a.getAttribute('href').slice(6);
  focusTree(id);
  card(id).open = true;
  card(id).querySelector('summary').focus({preventScroll:true});
  card(id).scrollIntoView({block:'nearest'});
}));
find('#reset').onclick = () => focusTree(null);
find('#all').onclick = () => {
  const expand = cards.some(c => !c.open);
  cards.forEach(c => c.open = expand);
  focusTree(null);
};
function update() {
  find('#all').textContent = cards.every(c => c.open) ? '收起全部' : '展开全部';
}
cards.forEach(c => c.addEventListener('toggle',update));
find('#print').onclick = () => window.print();
let saved;
window.addEventListener('beforeprint', () => {
  saved = cards.map(c => c.open);
  cards.forEach(c => c.open = true);
});
window.addEventListener('afterprint', () => cards.forEach((c,i) => c.open = saved[i]));
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controlled", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    write(args.controlled, args.output)
