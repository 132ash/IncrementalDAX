"""Render the public paired replay tables as one offline HTML document."""
import argparse
import csv
import json
from math import isfinite
from pathlib import Path

from evaluation.workloads.runner.policy import AGENT_CAPS, EXPLORE_CAPS

METRICS = {
    "peak_gib": ("内存峰值", "GiB"), "avg_gib": ("平均驻留", "GiB"),
    "gib_s": ("内存积分", "GiB·s"), "seconds": ("整图时延", "s"),
    "tool_mean_ms": ("工具均值", "ms"), "child_ms": ("候选工具均值", "ms"),
    "tool_p95_ms": ("工具 P95", "ms"), "child_p95_ms": ("候选工具 P95", "ms"),
    "first_p95_ms": ("恢复至首反馈 P95", "ms"), "start_s": ("首次启动", "s"),
    "prefix_tool_s": ("发布工具合计", "s"), "create_ms": ("快照创建合计", "ms"),
}


def load(directory, agent=False):
    def index(name, *keys):
        with (directory / name).open(encoding="utf-8", newline="") as source:
            rows = list(csv.DictReader(source))
        table = {tuple(row[k] for k in keys): row for row in rows}
        if len(table) != len(rows):
            raise ValueError(f"duplicate rows in {name}")
        return table

    runs = index("runs.csv", "graph", "round", "arm")
    pairs = index("pairs.csv", "graph", "round")
    data = []
    for graph in AGENT_CAPS if agent else EXPLORE_CAPS:
        rounds = []
        for rnd in ("r1", "r2"):
            pair = pairs.pop((graph, rnd))
            s, i = (runs.pop((graph, rnd, arm)) for arm in "SI")
            positions = [int(s["position"]), int(i["position"])]
            if positions[1] - positions[0] != {"S": 1, "I": -1}[pair["first"]]:
                raise ValueError(f"wrong order for {graph} {rnd}")
            values = []
            for key in METRICS:
                a, b, pct = float(s[key]), float(i[key]), float(pair[key + "_pct"])
                # The audit rounds both absolute values and percentages to six decimal places.
                ratio = 1 + pct / 100
                if not (0 < a and 0 < b and all(map(isfinite, (a, b, pct)))
                        and abs(a * ratio - b) <= 0.51e-6 * (1 + ratio + a / 100)):
                    raise ValueError(f"inconsistent {graph} {rnd} {key}")
                values.append([a, b, pct])
            rounds.append(dict(pos=positions, values=values))
        if len({r["pos"][0] < r["pos"][1] for r in rounds}) != 2:
            raise ValueError(f"expected reversed order for {graph}")
        task, policy = graph.split("-agent-" if agent else "-explore-")
        data.append(dict(task=task, policy=policy, rounds=rounds))
    if runs or pairs:
        raise ValueError("unexpected rows")
    return data


PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>IDAX · 端到端配对回放</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:1170px;padding:26px 3%;background:#f5f7fa;color:#162941;
font:14px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums;--teal:#00786e;--rust:#b04019}
h1{font-size:23px;margin:0}h1 span{color:var(--teal);margin-right:14px}
p,small{color:#55657b}p{margin:6px 0 16px}small{font-size:12px}
#cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(137px,1fr));gap:9px}
select,button,section{border:1px solid #dae1ea;background:white;border-radius:10px;color:inherit;font:inherit}
button{cursor:pointer;text-align:left;padding:10px 14px}button:hover,button[aria-pressed=true]{border-color:var(--teal)}
button[aria-pressed=true]{background:#f0fcf9;box-shadow:inset 0 2px var(--teal)}
button b{display:block;font-size:22px}.down{color:var(--teal)}.up{color:var(--rust)}
nav{display:flex;gap:8px;flex-wrap:wrap;margin:22px 0 10px}select{padding:6px;border-radius:7px}
#scope{display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin:10px 0}
section{overflow:auto;max-height:70vh}table{border-spacing:0;width:100%;white-space:nowrap;text-align:right}
th,td{padding:8px 12px;border-bottom:1px solid #e9edf2}th{position:sticky;top:0;background:#edf2f7;z-index:1;font-size:13px}
th:first-child,td:first-child{text-align:left}tr:hover{background:#f3f9fc}td small{margin-left:8px}
td b{font-weight:600}td em{font-style:normal;color:#91a1b5;margin:0 6px}
.bar{display:inline-block;position:relative;width:clamp(52px,8vw,95px);vertical-align:middle;margin-right:8px;
height:12px;background:linear-gradient(to right,transparent 49%,#b8c6d5 49% 51%,transparent 51%)}
.bar i{position:absolute;top:3px;height:6px;border-radius:2px;background:currentColor}
strong{display:inline-block;min-width:70px}footer{font-size:12px;color:#55657b;margin:14px 0}
@media(max-width:900px){.bar{display:none}td,th{padding:8px}body{padding:16px 12px}}
</style>
<h1><span>IDAX</span>端到端配对回放</h1>
<p>S 仅共享基础镜像，I 启用增量共享和索引交接。两臂均开启按需预读，第二轮反转执行顺序。</p>
<div id="cards"></div>
<small>上方按所选任务和策略计算配对比值的几何平均变化及下降次数。方向筛选只影响下表。点击指标切换明细。</small>
<nav>
<select id="metric" aria-label="指标"></select>
<select id="task" aria-label="任务"><option value="">全部任务</option></select>
<select id="policy" aria-label="策略"><option value="">全部策略</option></select>
<select id="filter" aria-label="变化方向"><option>全部变化</option><option>任一轮增加</option>
<option>任一轮增加超过 5%</option><option>两轮方向相反</option><option>两轮均下降</option></select>
<select id="order" aria-label="排序"><option>按任务排列</option><option>增幅最大优先</option><option>轮间差最大优先</option></select>
</nav>
<div id="scope"><b id="count" aria-live="polite"></b><small>变化 = (I / S − 1) × 100%&emsp;
<span class="down">负值下降</span>　<span class="up">正值增加</span>　轮间差为两次变化率的绝对差</small></div>
<section><table><thead><tr><th>任务 / 策略</th><th>第一轮　S → I</th><th>变化</th>
<th>第二轮　S → I</th><th>变化</th><th>轮间差 / 百分点</th></tr></thead><tbody></tbody></table></section>
<footer>数值始终按 S → I 展示，悬停原值可查看执行位次。峰值取 cgroup 高水位，平均驻留和积分按整图时间裁窗。
每图有 12 次工具调用，其中 8 次候选求解，11 次恢复。按最近秩计算的单图 P95 等于最大值。两轮复用同一组封存镜像。</footer>
<script>
const [metrics, graphs] = __DATA__;
const $ = id => document.getElementById(id);
const names = {c4:"C4",sqlite:"SQLite",hf:"DistilBERT",tokens:"SFT 检索",retail:"Retail",maven:"Maven",django:"Django",xarray:"Xarray",
               bpo:"BPO",tvcache:"TVCache",patr:"PATR"};
const color = n => n < 0 ? "down" : n > 0 ? "up" : "";
const pct = n => (n < 0 ? "−" : n > 0 ? "+" : "") + (n && Math.abs(n)<0.005 ? Math.abs(n).toPrecision(1) : Math.abs(n).toFixed(2)) + "%";
const codeTasks = ["django", "xarray"];
if (graphs.some(g=>codeTasks.includes(g.task))) {
  $("task").add(new Option("六个数据任务","data"));
  $("task").add(new Option("两个代码对照","code"));
}
for (const key of ["task","policy"])
  for (const value of new Set(graphs.map(g => g[key]))) $(key).add(new Option(names[value],value));
metrics.forEach(([name,unit],k) => {
  $("metric").add(new Option(name+" · "+unit,k));
  if(k>=5) return;
  const button=document.createElement("button");
  button.onclick=()=>{$("metric").value=k; draw()};
  $("cards").append(button);
});
function draw(){
  const k=$("metric").selectedIndex, [name,unit]=metrics[k];
  const task=$("task").value, policy=$("policy").value;
  const scope=graphs.filter(g=>(!policy || g.policy===policy) &&
    (!task || g.task===task || task===(codeTasks.includes(g.task)?"code":"data")));
  document.querySelectorAll("button").forEach((b,j)=>{
    const changes=scope.flatMap(g=>g.rounds.map(r=>r.values[j][2]));
    const avg=100*Math.expm1(changes.reduce((s,p)=>s+Math.log1p(p/100),0)/changes.length);
    b.innerHTML=metrics[j][0]+`<b class="${color(avg)}">${pct(avg)}</b><small>${changes.filter(x=>x<0).length} / ${changes.length} 对下降</small>`;
    b.setAttribute("aria-pressed",k===j);
  });
  const rows=[];
  for (const g of scope) {
    const [a,b]=g.rounds.map(r=>r.values[k][2]), worst=Math.max(a,b);
    if ([true,worst>0,worst>5,a*b<0,worst<0][$("filter").selectedIndex])
      rows.push({...g,worst,gap:Math.abs(a-b)});
  }
  const sort=["","worst","gap"][$("order").selectedIndex];
  if(sort) rows.sort((a,b)=>b[sort]-a[sort]);
  $("count").textContent=`${name} · ${unit}　${rows.length} / ${scope.length} 图`;
  const scale=Math.max(1,...graphs.flatMap(g=>g.rounds.map(r=>Math.abs(r.values[k][2]))));
  function cells(r){
    const [s,i,p]=r.values[k], width=50*Math.abs(p)/scale, digits=unit==="ms"?2:3;
    return `<td title="S 第 ${r.pos[0]} 次 · I 第 ${r.pos[1]} 次">${s.toFixed(digits)}<em>→</em><b>${i.toFixed(digits)}</b></td>
    <td class="${color(p)}"><span class="bar"><i style="width:${width}%;${p<0?"right":"left"}:50%"></i></span><strong>${pct(p)}</strong></td>`;
  }
  document.querySelector("tbody").innerHTML=rows.map(g=>`<tr><td>${names[g.task]}<small>${names[g.policy]}</small></td>
    ${g.rounds.map(cells).join("")}<td>${g.gap.toFixed(2)}</td></tr>`).join("") || '<tr><td colspan="6">没有符合筛选条件的图</td></tr>';
}
document.querySelector("nav").onchange=draw;
draw();
</script></html>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tables", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--agent", action="store_true")
    args = parser.parse_args()
    data = json.dumps([list(METRICS.values()), load(args.tables, args.agent)], ensure_ascii=False, allow_nan=False)
    with args.output.open("x", encoding="utf-8") as stream:
        page = PAGE
        if args.agent:
            page = page.replace("端到端配对回放", "LLM 工具决策的配对回放").replace(
                "第二轮反转执行顺序", "第二轮固定图的位置并交换两臂顺序")
            data = data.replace("发布工具合计", "发布或查看源码合计")
        stream.write(page.replace("__DATA__", data))
