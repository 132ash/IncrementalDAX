# 当前测试进度

2026-12-31 · [任务索引](README.md) · [输入与摘要](../workloads/trajectories/README.md) · [下一步选题](NEXT.md) · [历史迁移与调度验收](../archive/test1-e2e.md)

**当前默认 IDAX 在 C4 BPO 完成一次独立整图复测，长序列验证待做。** 按当前四路三图协议，C4 冻结 3/3，正式计时通过 3/9。Maven 已有长序列和历史对照，两批采用不同的调度与核验规则。新一轮先用 BPO 选题，再完成入选任务的三图。

## 各批次到哪一步

| 批次与范围 | 采样与冻结 | 系统验证 | 结论与未完成项 |
| --- | --- | --- | --- |
| [C4 40N9xYUg](c4/batches/40N9xYUg/ACCEPTANCE.md) | 自然三图通过，BPO / PaTR / TVCache 各 17 / 36 / 23 次 TOOL | [BPO 三组通过](c4/batches/40N9xYUg/rollout/status.csv)。PaTR S 首差，后五组未开始 | [g0p1 第三次工具](c4/batches/40N9xYUg/rollout/divergence.csv)的磁盘可用空间差 4 KiB。按原规则停查，保留分母 |
| [C4 kVXvC4gp](c4/batches/kVXvC4gp/ACCEPTANCE.md) | 复用上批 BPO，图摘要 `4dcd9e11` | 独立 I 组 1/1，17 次工具、5 次交付、5 次终验，27/27 反馈一致 | 已选为默认。未在新内核上同版复测 S、D，未计入原批通过数 |
| [Maven tdBcsxQa](maven/batches/tdBcsxQa/ANALYSIS.md) | 三张自然图及准备阶段受控树。BPO 207 次，单路 34–45 次 | [原三策略两轮](maven/batches/tdBcsxQa/rollout/status.csv)共 18 次整图计时。另有 9 组诊断和 54 组独立后缀 | 原 BPO、PaTR 配受控 TVCache。保留原始首差和补充核验。最新 I 尚未测过 |
| [Maven nZFxdK9O](maven/batches/nZFxdK9O/ACCEPTANCE.md) | 同一实采路径派生八路受控树，85 次工具 | [仅 TVCache](maven/batches/nZFxdK9O/rollout/status.csv)，两轮六次整图计时通过 | 只用于早晚分叉形态研究，不增加实采任务数 |

[早期 C4 自动采样](c4/batches/rqWPq8JD/ACCEPTANCE.md)冻结 0/3、计时 0/9。[单切点工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)仅有 S 双回放。[分片页诊断](c4/batches/ITKvs5XD/ANALYSIS.md)和[优化过程各批](c4/README.md)分别保留。以上均不替代正式对照。

## 可以据此判断什么

- **同版对照。** [C4 BPO 原三组](c4/batches/40N9xYUg/rollout/effects.csv)同用 clear 内核。I 的峰值相对保留缓存的 TrEnv-X 同栈代理 S 低 13.40%，相对 D 低 4.60%。S 并非独立部署的原生 TrEnv-X。
- **默认配置。** [batched-report](../../improvements/dax-readahead/results/ACCEPTANCE.md#默认配置与回退) 保留共享读取、Linux 自动预读和 2 秒通知合并，关闭顺序读后回收。C4 本次峰值 8.056 GiB，整图 174.36 秒，相对历史 D 峰值低 11.23%、墙钟少 4.42 秒。跨构建单次差值不能推断稳定增益。
- **覆盖缺口。** C4 末波四路最多继续 3 次工具，Maven 六个侧枝会各自再执行 17–37 次。下一步优先验证较长后缀中，同版大产物经过多轮读取与局部修改后的内存和时延。详见[选题依据](NEXT.md#3-用同一张表选题)。

## 本次输入整理验收

目标是从一次干净检出恢复有效的三图输入，保持原始命令、父链、反馈摘要、失败与准入条件不变。新目录按任务和来源批次组织，归档[原目录验收](../archive/test1-e2e.md)。C4 旧计划原文保存在 `797daa855684`。没有补采、重跑系统或新增性能数据。

| 检查 | 本次结果 |
| --- | --- |
| [采样序列](../workloads/trajectories/index.csv)与[冻结图](../workloads/graphs/rollout/) | `evaluation/run.sh corpus verify` 核对 6 条公开序列、6 张自然图和 2 张受控图。`--raw` 从本机原件重新生成公开序列和自然图，全部一致 |
| 迁移与导出 | `c4`、`maven`、`maven-prefix`、`maven-stages` 四套导出合计 26 个文件，逐字节匹配原批文件。各自通过 `suite.plan`，重复导出到已有目录均被拒绝。仅检出 Git 文件也能核验公开序列、导出原 Maven 实测组合并复核两题的公开表 |
| 结果复算 | `evaluation/run.sh e2e verify c4` 与 `evaluation/run.sh e2e verify maven` 均通过。复核公开表，不改变已有计时缺项 |
| 离线测试 | `evaluation/run.sh test` 6 项，`evaluation/run.sh test rollout` 41 项含冒烟和两项新增输入回归，另核对[目录测试](tests/test_layout.py)。未改系统、任务逻辑和计时路径，未跑全量历史回归 |
| 交付检查 | `evaluation/run.sh check`、仓库布局、文档链接、暂存区及当前提交树检查通过。`check_git_contents.py --all-history` 仍报告 29 个历史生成目录路径。对照基线 `2d0cbfb8` 逐项相同，`evaluation/branching` 14 个、`evaluation/shale` 15 个。本次未改写历史 |
| 清理与保留 | 已移除临时导出。未启动服务、VM、挂载或快照。原批仍被审计与复算引用，保持原位。实验机上的完整轨迹仅本地保留，Git 保存去除输出后的逐操作序列、审计清单和可复原的图 |
