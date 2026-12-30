# 受控 GPT 测试资料整理与回执复算验收

2026-12-28 · 输入与计时基线 `fc7d9fe3` · [讨论入口](../README.md)

**通过。** 本次整理已有实验，未新增性能测量。核心标准是能区分人为规定和模型选择，能逐图追溯读写与快照数据，清理旧材料后仍可复算同一批正式结果和失败、长尾记录。

## 保留和迁移

- 本批方法、工作负载和性能分别见 [METHOD](../METHOD.md)、[WORKLOADS](../WORKLOADS.md)、[PERFORMANCE](../PERFORMANCE.md)。正式表继续使用 [GPT 原表](ACCEPTANCE.md)，Flash 与 Maven 独立复核不并入主表。
- 移除六个旧阶段目录及其过期指导、首版交接派生表、旧五图绘图工具和两份分散的复算说明。保留注册开关、失败与反例摘要，旧表和历史命令可从 [清理前版本](../../../../REFERENCES.md) 读取。在用的热度与首读校验、冷态诊断和全部相关回归迁入 `indexed-handoff` 或 `readiness`。已确定的执行计划保留原文、原路径。
- 新增 [24 行证据表](evidence.csv) 和[复算脚本](../scripts/evidence.py)。按图名与摘要连接 [48 对](pairs.csv) 和 [96 组](runs.csv)。两系统的两轮逻辑访问须相同，容量在各系统内按两轮取算术平均。

## 如何读取证据表

| 字段 | 定义与局限 |
| --- | --- |
| `saved_releases` | 执行保存的 VM **本次新发布**了几批数据。继承来的批次不重复计入。 |
| `cross_vm_uses`、`multihop_uses` | 每次求解消费一批祖先数据记一次，后者只计经过至少两次恢复的子集。代码任务没有数据发布，以上三项记 0。 |
| `saved_body_mib`、`selected_body_mib` | 按保存节点累计新发布主体及其中一次求解选用的部分，每批只计一次。BPO 主干四批各一次。其他图中不同节点独立产生的相同内容各计一次。 |
| `cross_vm_logical_mib` | 沿物理图的父链按后继每次求解累加来自祖先的字节，不含当前 VM 新生成的内容、元数据、评分和终验。以上三列容量仅对 C4、Maven、DistilBERT 有可核实的反馈，其他留空。 |
| `installed_mib`、`S_ram_mib`、`I_ram_mib` | I 安装的增量页数乘以 4 KiB，以及两边累计的新增 RAM 层大小。每次只取本次最新层。归还确认另见原表的 `discard_acked`，缺失不填零。 |
| `first_installed_mib`、`S_first_ram_mib`、`I_first_ram_mib` | 同上，仅计 BPO 的 `cut1`，并核对保存完成早于首次恢复。其余策略留空。 |

逻辑读不能推出物理共享帧数。C4 的读写分布受工具设计约束。若需证明开放式 Agent 的自然读写行为，需要独立采样。若需分解共享与快照成本，需要在独立诊断批次中匹配来源、版本和并发驻留。

## 验证与清理

从仓库根运行[离线检查](../../../../README.md#离线检查)。统一入口 133 项、阶段回归 278 项通过，图清单和布局检查通过。直接合并收集旧阶段时两个 `test_results.py` 同名，改用 pytest 的 `--import-mode=importlib` 后全部正常收集。核对 15 份锁定计划、五图 PLAN、五系统主实验原文与路径映射清单的摘要。GPT 图目录和 GPT、Flash 的原 CSV 均未修改。

用正式批次目录 `B` 执行以下命令。需要相应私有回执的读取权限，无需制备镜像、调用模型或启动 VM。完整回放和独立复核入口见[运行指导](../../../../../evaluation/docs/branching.md#重放指定批次的-24-张图)。

~~~bash
out=$(mktemp -d)
/usr/bin/python3 -EB -m improvements.rollouts.controlled.branching.scripts.matrix "$B" --branch-gpt report --round r1 r2 --output "$out/report"
/usr/bin/python3 -EB -m improvements.rollouts.controlled.gpt.scripts.patr "$B" "$out/report/runs.csv" "$out/report/patr-tools.csv"
for name in preparation runs pairs summary patr-tools; do
    cmp "$out/report/$name.csv" "improvements/rollouts/controlled/gpt/results/$name.csv"
done
/usr/bin/python3 -EB -m improvements.rollouts.controlled.gpt.scripts.evidence "$B" "$out/evidence.csv"
cmp "$out/evidence.csv" improvements/rollouts/controlled/gpt/results/evidence.csv
~~~

正式 96 组和另批 4 组的 9 张表全部复算一致。24 行证据表由原回执再次生成，逐字节一致。核对离线图与结果查看器、五图旧表汇总和迁移后的诊断入口。未重跑历史硬件诊断、旧模型采样或性能实验。未创建服务、快照、挂载或映射。临时报告和检查文件用后清除，原回执留在仓库外。
