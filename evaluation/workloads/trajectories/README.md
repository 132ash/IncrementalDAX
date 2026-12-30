# 真实工具轨迹与冻结图

[全部摘要](index.csv) · [冻结图目录](../graphs/rollout/) · [测试进度](../../test1-e2e/ACCEPTANCE.md) · [轨迹分析与原件位置](../../../docs/evaluation/trajectories.md)

## 从哪里读

下表每格先列上游 A 采样的工具次数，再列系统实际需要执行的冻结图 TOOL 节点数。点击左侧数字查看按波次和分支记录的 JSONL，右侧数字打开可直接用 `read_graph` 核验的图。主干发现、补采和完整复验计入采样。非零退出保留，固定检查与模型等待单列。

| 来源批 | BPO | PaTR | 自然 TVCache | 审计清单 |
| --- | --- | --- | --- | --- |
| C4 · 40N9xYUg | [27](c4/40N9xYUg/c4-rollout-bpo.jsonl) → [17](../graphs/rollout/c4/40N9xYUg/frozen/c4-rollout-bpo.json) | [36](c4/40N9xYUg/c4-rollout-patr.jsonl) → [36](../graphs/rollout/c4/40N9xYUg/frozen/c4-rollout-patr.json) | [50](c4/40N9xYUg/c4-rollout-tvcache.jsonl) → [23](../graphs/rollout/c4/40N9xYUg/frozen/c4-rollout-tvcache.json) | [manifest](../graphs/rollout/c4/40N9xYUg/audit/manifest.csv) |
| Maven · tdBcsxQa | [207](maven/tdBcsxQa/maven-rollout-bpo.jsonl) → [207](../graphs/rollout/maven/tdBcsxQa/frozen/maven-rollout-bpo.json) | [185](maven/tdBcsxQa/maven-rollout-patr.jsonl) → [185](../graphs/rollout/maven/tdBcsxQa/frozen/maven-rollout-patr.json) | [322](maven/tdBcsxQa/maven-rollout-tvcache.jsonl) → [322](../graphs/rollout/maven/tdBcsxQa/frozen/maven-rollout-tvcache.json) | [manifest](../graphs/rollout/maven/tdBcsxQa/audit/manifest.csv) |

- `trajectories/<任务>/<批次>/<图名>.jsonl` 每行一次操作。按 `wave`、`path`、`index` 定位，`parent` 和 `save` 记录父链和保存点。同波不同分支的行序不代表墙钟顺序。`TOOL` 含命令、标准输入、超时、退出状态和反馈摘要。`WAIT` 记录采样等待，`ARTIFACT`、`VERIFY` 为固定操作。只在隔离分支 VM 内按已登记协议执行工具。
- `index.csv` 将原始轨迹的 `sample_digest`、自然冻结图的 `digest` 和公开 JSONL 的 `trace_sha256` 绑定到图名。JSONL 保留采样时的反馈摘要。TVCache 对复用步骤按原来源折叠，独立复验时允许的时钟变化见[核验规则](../REPLAY.md#反馈一致性)。
- `graphs/rollout/<任务>/<批次>/frozen/` 存放原样冻结的三图和输入声明。对应 `audit/manifest.csv` 沿用冻结时登记。冻结图已去除模型等待和终端输出，保留可回放操作、决策来源和期望摘要。C4 的发现主干在 `natural` 中，成本回放只执行 `waves`。
- 本机的 `trajectories/<任务>/<批次>/raw/<图名>/trajectory.json` 为仅当前用户可读的完整轨迹，按仓库忽略规则排除。公开 JSONL 用于分析，不传给 `read_trajectory`。原始采样与系统批次继续保留独立审计链，凭据、原始反馈和运行层不随 Git 分发。

## 离线核验和导出

在仓库根运行。普通核验无需模型、VM、私有目录或管理员权限。`--raw` 额外读取本机六份完整轨迹，经原始读取器核对，再重建公开序列和自然图。两种检查都会验证两棵受控树。

~~~bash
evaluation/run.sh corpus verify
evaluation/run.sh corpus verify --raw
~~~

导出时指定一套输入和仓库外尚不存在的绝对目录。仅在需要实际回放或复算时导出。下例将 C4 的 `audit/` 和 `frozen/` 放入新批。

~~~bash
parent=$(mktemp -d /data/idax-inputs-XXXXXXXX)
evaluation/run.sh corpus export c4 "$parent/c4"
~~~

| 导出名 | 来源 | 使用范围 |
| --- | --- | --- |
| `c4` | [40N9xYUg](../graphs/rollout/c4/40N9xYUg/) 的三张自然图 | 原三图或已获准的独立 BPO。原批仅 BPO 完成三组计时 |
| `maven` | [tdBcsxQa](../graphs/rollout/maven/tdBcsxQa/) 的三张自然图 | 对照原始采样。自然 TVCache 无共享前缀 |
| `maven-prefix` | 同批 BPO、PaTR 及[准备步骤受控树](../graphs/rollout/maven/tdBcsxQa/controlled/)，304 次工具 | 原 Maven 三图实测使用的组合 |
| `maven-stages` | 上述 BPO、PaTR 及[早晚分叉受控树](../graphs/rollout/maven/nZFxdK9O/controlled/)，85 次工具 | nZFxdK9O 沿用同一清单，仅 TVCache 实测 |

[导出器](../common/graphs/corpus.py)从自然 TVCache 复用相同的模型回执和原始波次。两份 `controlled/tvcache.delta.json` 仅保存差异字段，另存各自的控制、JVM 和空间核验记录。导出时按 `base_digest` 复原完整 JSON，通过[整批准入](../common/graphs/rollout_inventory.py)后才写入新目录。差异文件不能直接用作回放图。

导出仅恢复冻结输入，未包含构建、镜像、服务、私有结果或新的系统准入。按[回放指引](../REPLAY.md)选择原协议和批次。新实验不得把历史协议、独立工程组和正式结果混为同一轮。
