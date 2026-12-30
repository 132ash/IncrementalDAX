# C4 主干的读写与手工分叉设计

2026-12-30 · [原批验收](ACCEPTANCE.md) · [逐路记录](rollout/paths.csv) · [来源摘要](rollout/sampling.csv)

**首选在第 5 次工具返回后分叉。** 父机刚写完分片，后面还有校验、原地还原和结果比对。这个选择来自对完整轨迹的复核。原批当时没有保存，下面的四路图为设计示意，已执行的仍只有一条主干。原批冻结 0/3，系统回放 0/9。

## 分片在哪一步产生，又在哪一步消失

上游 A 的 `trunk0`，1 vCPU、4 GiB，8 次 TOOL 退出码均为 0，提交后独立终验 4/4。按命令、程序和反馈判断文件操作，按工具执行前后的[根盘计数](../../../../AgentSandboxBench/scripts/evaluation_runtime.py)计算读写量。单位 MiB。

| TOOL | 事件 | 根盘读 | 根盘写 | 真实操作及返回后的状态 |
| ---: | --- | ---: | ---: | --- |
| 1 | e2 | 3.99 | 0.00 | 查看环境和语料目录 |
| 2 | e4 | 16.07 | 0.00 | 写出两个程序。此时可分出不同实现或测试路线 |
| 3 | e6 | 17.89 | 0.00 | 小样往返、边界与拒绝用例通过 |
| 4 | e8 | 16.77 | 0.00 | 确认 9,898 份输入和两个脚本摘要。此时分叉会让各路分别生成分片 |
| **5** | **e10** | **817.29** | **602.20** | 全量打包，记录的程序退出码和工具退出码均为 0。分片尚未被后续校验读取 |
| 6 | e12 | 1,592.80 | 0.05 | 读原文、元数据和全部数据分片，比较拼接摘要并写出原文清单。分片保留 |
| 7 | e14 | 795.94 | 566.06 | 解码器移走分片目录，读取分片，写出还原文件，清理临时目录。原分片不再可用 |
| 8 | e16 | 2,435.92 | 104.47 | 逐文件及拼接比对原文与还原结果。两边均为 9,898 份，名称和内容一致 |

第 6 步看到 52 个数据分片和 1 个元数据文件，合计 817,857,213 字节，约 779.97 MiB。检查程序只读这些分片。结合第 5 步的写入逻辑和返回值，可以回溯定位这次生成。原在线探针没有采集到第 5 步的版本证据，不能追认旧批 P0。

根盘统计覆盖整台 VM 的根设备，排除内存快照设备。读写会受缓存、预读及跨工具延迟写回影响。第 2 步写出脚本时设备写量仍为零。第 8 步读量最大，却已经读不到原分片。按单步读写峰值选点会误判对象的生命周期。

## 四路示例与正式三图的区别

以下 1 条原路加 3 条新路仅示意分片可供多个后继使用。正式实验按[三图计划](../../../NEXT.md)由 Codex 分别设计 BPO、PaTR、TVCache。BPO 在主干之外另采四路，PaTR 逐代选父，TVCache 从完整提交中选出三级分叉。示例不能替代其中任何一图。

~~~text
原始轨迹   T1 → T2 → T3 → T4 → T5 → T6 校验 → T7 还原 → T8 比对 → 提交

拟建图     同批真实前缀至 T5 → 保存并退出父 VM
                                ├─ 路 1 复验原始后续操作
                                ├─ 路 2 从 T5 的真实历史独立续采
                                ├─ 路 3 从 T5 的真实历史独立续采
                                └─ 路 4 从 T5 的真实历史独立续采
~~~

这是 1 条原路加 3 条新路的四叶树。若按[现行 BPO](../../../NEXT.md)的预算做，则主干另计，切点后再采四条。手工指定切点和亲缘关系，工具仍由实际求解产生。四路不强制采用不同算法，也不预设一定读取分片。

- **为什么选 T5。** 原路后面两次不同操作都消费同一批分片。同期 PaTR 的 g0p0 在打包后先复制分片，g0p1 直接还原并核验，说明任务存在多种自然走法。这两路有各自的脚本和父状态，不能把它们的命令接到这条主干上。
- **T6 也有价值。** 此时已经确认分片布局和内容，还剩全量还原。若需研究不同深度的父快照，可在 T5 留两路，沿原路执行 T6 再留两路，四路同波恢复。到 T6 的父机已经读过分片，缓存状态可能不同。此处是校验进展，原规则没有把它认作解码进展。
- **T7 对应另一个问题。** 若希望研究多个消费者核验同一批已还原文件，可以考虑此处。剩余工作较少，且共享对象已变，不计入分片共读。

## 怎样从观察走到实采

当前三图入口仍依赖在线阶段判据。后续在同一批登记中分别记录三图的构图决定。Codex 选点，执行器按来源轨迹和工具序号定位，负责验证、保存与恢复。原有阶段标签可供参考，带日志重定向的命令同样可以依据真实反馈和产物复核。

1. 在独立登记中保留自然主干、输入、模型、完整反馈和失败分母。让 Codex 在系统计时前看整路工具，标出新增文件、后续读者、覆盖或删除位置和剩余工作。固定来源摘要、分支、工具序号和拟派生路数。这里的 T5 只定位本条轨迹，换主干就重新看。
2. 若没有保留快照，在相同环境的干净 A 中按原顺序重放所选前缀，逐步核对命令、真实反馈、持久 shell 和产物状态。只在完整工具返回处保存。历史不匹配时不沿用后续决策。例如本批第一步目录时间曾发生变化，回放允许的格式差异不能充当相同模型历史。可在新批以实际历史继续取得新的自然主干。
3. 先用两路验证能从同一父快照恢复、独立写入和完成终验。模型只见本路及祖先，不能看到原主干的未来步骤、其他分支或性能目标。确认后再做四路。记录实际读者、重新打包、提前提交、重复、超时和失败。缺少共读则如实报告。
4. 先保留并冻结自然图，需要派生时独立冻结受控 TVCache 树并记录来源。正式清单固定 BPO、PaTR 和一张 TVCache，三图各在 S、D、I 上回放一次。依据工作负载的共读机会选点，在得到系统收益前确定，保留所有结果。人工选择的共享场景不能说明自然出现频率或平均收益。

## 复算与验收

仅复核既有资料。核对 BPO 原始轨迹和结果摘要，逐项匹配 8 个工具的派发、命令、反馈与根设备代次。下列命令在原机仓库根运行，仅打印工具序号、事件和读写 MiB。设备计数见[采集位置](../../../../workloads/runner/engine.py)。每扇区 512 字节。

~~~bash
sudo -n unshare --net /usr/bin/python3 -EB - <<'PY'
import csv, hashlib, json
from pathlib import Path

p = Path('/data/idax-c4-three-rqWPq8JD/upstream/sample/c4-rollout-bpo')
table = Path('evaluation/test1-e2e/c4/batches/rqWPq8JD/rollout/sampling.csv')
row, = [r for r in csv.DictReader(table.read_text().splitlines()) if r['graph'] == p.name]
result = (p / 'result.json').read_bytes()
assert hashlib.sha256(result).hexdigest() == row['result_sha256']
g = json.loads((p / 'trajectory.json').read_bytes())
digest = g.pop('digest')
body = json.dumps(g, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
assert hashlib.sha256(body).hexdigest() == digest == row['sample_digest']
path, = g['waves'][0]['paths']
ops = [o for o in path['ops'] if o['kind'] == 'TOOL']
events = [e for e in json.loads(result)['events'] if e['kind'] == 'TOOL']
def log(name):
    rows = [json.loads(s) for s in (p / name).read_bytes().splitlines()]
    by_id = {r['event']: r for r in rows}
    assert len(by_id) == len(rows) == 10
    return by_id
sent, got = log('dispatch.jsonl'), log('feedback.jsonl')
assert len(ops) == len(events) == 8 and sent.keys() == got.keys()
for i, (op, e) in enumerate(zip(ops, events), 1):
    k = e['event_id']
    assert sent[k]['branch'] == got[k]['branch'] == e['branch_id'] == path['id'] == 'trunk0'
    assert sent[k]['command'] == got[k]['command'] == op['command']
    assert got[k]['actual']['exit_code'] == e['exit_code'] == 0
    a, b = e['before'], e['after']
    assert a['diskseq'] == b['diskseq']
    print(i, k, *(format((b[s] - a[s]) / 2048, '.2f') for s in ('read_sectors', 'write_sectors')))
PY
~~~

本次没有创建 VM、快照、挂载或临时导出，没有执行模型命令、重新采样或测量系统性能。真实继承、并发共读与成本差异均待独立验证。原批缺项和只读计划保持原状。
