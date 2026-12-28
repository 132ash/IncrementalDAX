# IDAX 实验与证据

**讨论当前测试方式，从 [current/](current/README.md) 开始。** 这里对齐同一批 GPT 轨迹的[实验方法](current/METHOD.md)、[八个任务的读写特征](current/WORKLOADS.md)和[性能与限制](current/PERFORMANCE.md)。24 张图均在同一宿主做了两轮换序，共 48 对。TrEnv-X 由同栈仅共享基础镜像的 S 代理。

[生效开关](STATUS.md) · [回放命令](../evaluation/docs/branching.md) · [五系统实验设计](../evaluation/docs/README.md) · [旧路径和受保护计划](REFERENCES.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)

## 保留哪些结果

| 需要核对的内容 | 入口 |
| --- | --- |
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
