# IDAX 实验与证据

**讨论当前测试方式，从 [current/](current/README.md) 开始。** 这里对齐同一批 GPT 轨迹的[实验方法](current/METHOD.md)、[八个任务的读写特征](current/WORKLOADS.md)和[性能与限制](current/PERFORMANCE.md)。24 张图均在同一宿主做了两轮换序，共 48 对。TrEnv-X 由同栈仅共享基础镜像的 S 代理。

[生效开关](STATUS.md) · [回放命令](../evaluation/docs/branching.md) · [五系统实验设计](../evaluation/docs/README.md) · [旧路径和受保护计划](REFERENCES.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)

## 保留哪些结果

| 需要核对的内容 | 入口 |
| --- | --- |
| 开放式八任务在原版 S、每次保存清理的 S 和 I 上，分叉后能少占多少物理副本 | [EPCC Flash 采样要求](current/ADJUSTMENTS.md#epcc-采样与离线构图) · [进度与卡点](current/PROGRESS.md) · [实验设计](current/ADJUSTMENTS.md) · [八题接口](rollouts/TASKS.md) · [三组回放](rollouts/REPLAY.md)。`deepseek-v4-flash`、`high`，不设 token 或轨迹预算。新批已通过最小探测，轨迹 0/24。[历史 Codex 批次](rollouts/results/codex/ACCEPTANCE.md)已停止 |
| 各候选在分叉后生成的分片都会被完整读取，保存和交付成本怎样变化 | [C4 双方案交付验收](delivery/results/ACCEPTANCE.md) · [冻结命令](../evaluation/workloads/graphs/sessions/c4-delivery.json) · [分阶段结果](delivery/results/runs.json) · [页级观测](delivery/results/pages.json) |
| 同题的两个自由 shell 分支，继承页失效后能否重新共享 | [Maven 离线开发验收](refill/results/ACCEPTANCE.md) · [冻结命令](../evaluation/workloads/graphs/sessions/maven-offline-smoke.json) · [页级结果](refill/results/pages.json) · [独立计时](refill/results/cost.json) |
| 当前 GPT 的图、采样与实测 | [验收](gpt/results/ACCEPTANCE.md) · [采样](gpt/results/sampling.csv) · [逐组原值](gpt/results/runs.csv) · [汇总](gpt/results/summary.csv) · [本次整理与复算](current/results/ACCEPTANCE.md) |
| 同一探索规则下的独立 Flash 对照 | [Flash 验收](branching/results/ACCEPTANCE.md) · [共用回放器](branching/scripts/matrix.py) · [来源核账](branching/scripts/provenance.py) |
| 预制镜像、逐组冷态、延迟和预读取舍 | [stream](stream/results/ACCEPTANCE.md) · [慢样本](latency/results/ACCEPTANCE.md) · [准备与核验](readiness/results/ACCEPTANCE.md) |
| 旧图与机制对照 | [索引交接和定向归还](indexed-handoff/results/ACCEPTANCE.md) · [固定拓扑 EPCC](llm/results/ACCEPTANCE.md) · [五图单轮](agent-rollout/results/ACCEPTANCE.md) · [标准 KVM 与回归证据](standard-kvm/results/EVIDENCE.md) |

各批次的构建、任务和分母有差异，不能混入 GPT 主表。回放脚本按图摘要区分 GPT 和 Flash。旧阶段中仍供回放、复算或回归测试使用的模块继续保留。

## 离线检查

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider improvements
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
~~~

上述命令从仓库根执行。隔离导入可让不同阶段的同名测试同时运行。完整私有回执复算见[本批验收](current/results/ACCEPTANCE.md)。
