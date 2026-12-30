# 有效轨迹、冻结图与工具序列

2026-12-31 · [仓内输入](../../evaluation/workloads/trajectories/README.md) · [测试进度](../../evaluation/test1-e2e/ACCEPTANCE.md) · [C4 三图验收](../../evaluation/test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md) · [默认版 BPO](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md) · [Maven 三图](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)

**C4 当前可对照的 BPO 整图执行 17 次工具，单条完整路径为 8–10 次。** 现存 Maven BPO 有 207 次工具，单路 34–45 次。研究长序列时可以先用 Maven 检查已有覆盖，再决定是否采新任务。

## 去哪里找原件

**查看工具路径和冻结图可直接使用仓库。** [采样序列](../../evaluation/workloads/trajectories/README.md)按原顺序保留命令、等待、退出状态和反馈摘要。[冻结图目录](../../evaluation/workloads/graphs/rollout/)按任务和批次保存三图、清单及受控树。系统成本表仍在 `test1-e2e`。

| 任务 | 逐操作轨迹 | 冻结图和派生记录 |
| --- | --- | --- |
| C4 | [40N9xYUg](../../evaluation/workloads/trajectories/c4/40N9xYUg/) | [完整三图](../../evaluation/workloads/graphs/rollout/c4/40N9xYUg/frozen/) |
| Maven | [tdBcsxQa](../../evaluation/workloads/trajectories/maven/tdBcsxQa/) | [自然三图](../../evaluation/workloads/graphs/rollout/maven/tdBcsxQa/frozen/) · [准备阶段受控树](../../evaluation/workloads/graphs/rollout/maven/tdBcsxQa/controlled/) · [早晚分叉受控树](../../evaluation/workloads/graphs/rollout/maven/nZFxdK9O/controlled/) |

下表中的绝对路径是实验机上的原审计批次。复核工具输出原文或运行回执时再使用。

| 要查什么 | 实验机上的位置 | 仓内入口 |
| --- | --- | --- |
| C4 真实轨迹 | `/data/idax-c4-three-40N9xYUg/upstream/sample/c4-rollout-{bpo,patr,tvcache}/` | [采样与图摘要](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/sampling.csv) · [各路终态](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/paths.csv) · [逐工具读写](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/tools.csv) |
| C4 冻结三图 | `/data/idax-c4-three-40N9xYUg/frozen/c4-rollout-{bpo,patr,tvcache}.json`，同目录有 `c4.input.json`，同批 `audit/` 留审批清单 | [构图决定](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/decisions.csv) · [节点、父链与前缀深度](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/prefixes.csv) |
| 原同版 S、D、I | `/data/idax-c4-system-gVrjN825/` | [整图成本](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/cost.csv) · [三图执行状态](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/status.csv) |
| 当前默认 I | `/data/idax-c4-batched-kVXvC4gp/c4-rollout-bpo-shared-reads-I/replay/c4-rollout-bpo/C/result.json` | [工具计时](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/tools.csv) · [终验窗口](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/terminal.csv) · [整图成本](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/cost.csv) |
| Maven 原始三图 | `/data/idax-maven-three-tdBcsxQa/` 下的 `upstream/sample/maven-rollout-*/trajectory.json` 和 `frozen/maven-rollout-*.json` | [原始采样](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/sampling.csv) · [两轮实测](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#两轮整图成本) |

采样目录中的 `trajectory.json` 保存采样轨迹，`dispatch.jsonl`、`feedback.jsonl` 记录派发和反馈，C4 的 `design/` 保存构图决定。两题都用 `sampling.csv` 中的 `digest` 核对自然冻结图。C4 还列出 `sample_digest` 和 `result_sha256`，分别对应轨迹和上游采样回执。系统回放的结果摘要另见 `cost.csv`。在默认版 C4 的成本表中，`round=r1` 的 I 是原 I，`round=trial` 的 I 是独立工程批。

## C4 的三个计数口径

| 图 | 冻结图摘要前缀 | 在线采样 TOOL | 冻结整图 TOOL | 单路 TOOL | 保存点的累计工具深度 | 系统执行状态 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| BPO | `4dcd9e11` | 27 | 17 | 8–10 | 5、9 | 原三组通过，新版 I 另测 |
| PaTR | `44220306` | 36 | 36 | 3–10 | 3、5、9 | S 首代反馈分歧，停查 |
| TVCache | `60d4c54b` | 50 | 23 | 8–11 | 2、5、9 | 已冻结，未计时 |

在线计数包括发现、重建和复验。冻结整图按每个实际执行节点计一次，单路沿父链累加到终验，PaTR 包含剪枝路径。三图共计 76 个冻结 TOOL 节点。该数只描述图规模。正式计时通过 3/9 组，均来自 BPO。PaTR 的磁盘空间反馈相差 4 KiB，详见[首差](../../evaluation/test1-e2e/c4/batches/40N9xYUg/ANALYSIS.md#patr-为何停在第一代)。

### BPO 的 17 次工具如何分布

| 执行段 | 继承位置 | 新执行 TOOL | 到达该终点的累计 TOOL |
| --- | --- | ---: | ---: |
| 主干 `trunk0 → trunk1 → trunk2` | 冷启动，T5、T9 各保存一次 | 5 + 4 + 1 | 10 |
| `b0p0`、`b0p1` | T5 | 3、3 | 8、8 |
| `b1p0`、`b1p1` | T9 | 0、1 | 9、10 |

整图共 **10 + 3 + 3 + 0 + 1 = 17** 次。在线采样还执行了 10 步独立发现主干，共计 27 次 TOOL，另有 12 次固定检查。系统回放的 **27 份反馈**来自 17 次 TOOL、5 次固定交付 ARTIFACT 和 5 次终验 VERIFY。将五条路径各自从头展开会得到 45 次，包含重复的公共前缀。一次 TOOL 可以执行多条 shell 命令，非零退出也计入。

**C4 主要测大文件共读和并发终验。** T5 打包 9,898 个文件，T9 后同一版 22 个分片仍保留。末波四路中三路复制并解码，另一路直接交付。[默认版工具表](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/tools.csv)中，T5 用 40.09 秒，最慢五次合计占 17 次工具用时之和的 82.64%。各路并发，不能把该占比解释为整图墙钟占比。最长路径只有 10 步，末波最长后缀只有 3 步。

## 长序列已有覆盖与缺口

**先看 Maven BPO，再补长序列与大产物共存的任务。** [历史 Maven](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md) 的 BPO 在第 5、8、17 次工具后保存，7 条完整路径长 34–45 步，6 个侧枝在恢复后各继续 17–37 步。207 次工具中有 27 次非零退出，7 条路径最终全部通过。该批旧版 I 相对 S 的两轮峰值分别低 17.93% 和 15.74%。当时 A 采样每台 2 vCPU、8 GiB，回放每台 1 vCPU、4 GiB。该批的调度、[JVM 反馈核验](../../evaluation/workloads/REPLAY.md#maven-三图回放的附加核对)和内核与当前工程批有差异。当前默认版本尚未测过这张图。

| Maven 图 | 整图 TOOL | 单路 TOOL | 来源 |
| --- | ---: | ---: | --- |
| BPO | 207 | 34–45 | 原图，7 个终点 |
| PaTR | 185 | 4–47 | 原图，含剪枝 |
| 自然 TVCache | 322 | 32–50 | 八路首步互异，无共享前缀 |
| [准备阶段受控树](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/tree.csv) | 304 | 32–49 | `tdBcsxQa` 的 `controlled/frozen/maven-rollout-tvcache.json`，原三图成本表使用此树 |
| [早晚分叉受控树](../../evaluation/test1-e2e/maven/batches/nZFxdK9O/rollout/tree.html) | 85 | 29–32 | `/data/idax-maven-stages-nZFxdK9O/controlled/frozen/maven-rollout-tvcache.json`，单条实采路径派生 |

长序列更容易暴露持续的短调用开销、多次保存后的版本累积，以及旧数据反复重读时的成本。选题时优先找自然形成的“构建或预处理 → 多路读取 → 局部修改 → 再保存和重读”，例如多模块构建后的增量修复与测试。记录每路工具数、恢复后工具数、同版共读字节、改写比例、保存深度和首反馈时延。用这些量解释收益，避免靠拆命令延长序列。

## 复核记录

在仓库根运行以下命令可离线核验公开表，不需要原始命令、模型或 VM。

~~~bash
evaluation/run.sh corpus verify
evaluation/run.sh e2e verify c4
evaluation/run.sh e2e verify maven
~~~

只看仓内数据也能复核 C4。按图对 `prefixes.csv` 的 `tools` 列求和得整图次数，取 `fixed=2` 各行的 `tool_depth` 得每条终止路径的长度。在线采样次数取该批 `tools.csv` 每图行数。默认版的计时表另取 `tools.csv` 中 `variant=shared` 的 17 行。

从仓内自然图复核单路长度时，每个节点只加本段 TOOL，沿父节点累计深度，到含 VERIFY 的终点记一次。受控树先按[导出方法](../../evaluation/workloads/trajectories/README.md#离线核验和导出)还原完整图，再使用相同计数方法。

~~~bash
/usr/bin/python3 -EB - <<'PY'
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph

for path in sorted((GRAPHS / "rollout").glob("*/*/frozen/*-rollout-*.json")):
    graph = read_graph(path)
    depth, leaves, total = {None: 0}, [], 0
    for wave in graph["waves"]:
        for p in wave["paths"]:
            n = sum(o["kind"] == "TOOL" for o in p["ops"])
            total += n
            depth[p["id"]] = depth[p["parent"]] + n
            if any(o["kind"] == "VERIFY" for o in p["ops"]):
                leaves.append(depth[p["id"]])
    print(path.name, graph["digest"][:8], total, sorted(leaves))
PY
~~~

迁移后核对了两批实采轨迹、六张自然图与 Maven 两棵受控树。四套导出包与原件逐字节一致。C4 采样、原系统对照和最新工程批的三张冻结图也一致。没有补采、替换图或新增计时，现有 [IDAX 工程准入](../../evaluation/workloads/tasks/c4/shared_reads.py)只覆盖指定 C4 BPO。
