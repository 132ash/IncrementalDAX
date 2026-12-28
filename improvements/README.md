# IDAX 优化与测试

这里保留阶段计划、特定批次的核验逻辑、证据和验收。日常构建与回放从[统一入口](../evaluation/README.md)开始，开关和回退见[生效清单](STATUS.md)。

| 阶段 | 工作范围 | 证据与复算 |
| --- | --- | --- |
| [标准 KVM](standard-kvm/results/ACCEPTANCE.md) | 定制宿主基线、同机换核、上游对照与小图优化 | [当前组合](standard-kvm/results/CURRENT.md) · [父 VM 等待](standard-kvm/results/PARENT.md) · [恢复和冻结](standard-kvm/results/LIFECYCLE.md) · [早期实验](standard-kvm/results/EVIDENCE.md) |
| [真实 Agent 回放](agent-rollout/results/ACCEPTANCE.md) | 按[原计划](agent-rollout/PLAN.md)完成 Xarray、Django 和 Ruff 的五对单轮初测 | [逐图数据与复算](agent-rollout/results/REPRODUCE.md) · [封层、交接与压实](hpdc27/results/ACCEPTANCE.md#五图机制复核) |
| [六任务运行图](workload-matrix/results/ACCEPTANCE.md) | 三类策略各六张图，同构建基础镜像共享 S 和完整 IDAX C 对照 | [任务、采样与回放](../evaluation/workloads/README.md) |
| [缓存热度与定向归还](cache-reuse/results/ACCEPTANCE.md) | C4 四次发布、全库重读与 Ruff 长图，核对后续需求、快照大小和工具时延 | [实验设计](../evaluation/docs/cache-reuse.md) · [回放](../evaluation/workloads/README.md#c4-四次发布实验) · [复算](cache-reuse/scripts/audit.py) |
| [写入索引与独立归还](indexed-handoff/results/ACCEPTANCE.md) | 以本代写入位图发现候选，单独测定向归还和交接成本 | [构建](../evaluation/setup/README.md#索引交接-guest) · [回放](../evaluation/workloads/README.md#按写入索引交接) · [复算](indexed-handoff/scripts/audit.py) |
| [DAX 首读与多分支探索](firstread/results/ACCEPTANCE.md) | 批量准备已交接的只读数据，六个任务各四次发布与八路求解 | [独立构建](../evaluation/setup/README.md#首读批量准备-guest) · [十八图](../evaluation/workloads/README.md#运行图) · [复算](firstread/scripts/audit.py) |
| [冷启动与工具长尾](tail/results/ACCEPTANCE.md) | 在同一 firstread 内核上分别验证基础镜像按需预读和复用制备镜像 | [冷启动复测](../evaluation/workloads/README.md#重复冷启动) · [分段复算](tail/scripts/audit.py) |
| [六任务端到端复测](readiness/results/ACCEPTANCE.md) | 同构建、同预读、同冷态，比较仅共享基础镜像和完整 IDAX。核对顺序效应和整图积分 | [命令与计量](../evaluation/docs/replay.md) · [逐图结果](readiness/results/summary.csv) · [复算](readiness/scripts/audit.py) |
| [EPCC 八任务实验](llm/results/ACCEPTANCE.md) | 六个数据任务和两个代码对照，24 张在线采样图，离线配对比较 S 与 IDAX | [采样与回放](../evaluation/docs/agent.md) · [决策核账](llm/scripts/provenance.py) · [逐图结果](llm/results/summary.csv) |
| [SQLite 与 DistilBERT 时延复核](stream/results/ACCEPTANCE.md) | 四张 EPCC 图共用封存后备，比较三个内核，分解发布与候选耗时 | [对照](stream/results/comparison.csv) · [设备诊断](stream/results/diagnostic.csv) · [BPO 换序复核](stream/results/recheck.csv) |
| [GPT 多分支采样与两系统复测](gpt/results/ACCEPTANCE.md) | EPCC 单模型采样，24 图换序回放 S 和 IDAX，核对慢发布与四路重叠时的 I/O 等待 | [采样](gpt/results/sampling.csv) · [原值](gpt/results/runs.csv) · [配对](gpt/results/pairs.csv) · [汇总](gpt/results/summary.csv) · [复现](../evaluation/docs/branching.md) |
| [Flash 多分支 EPCC 采样与两系统对照](branching/results/ACCEPTANCE.md) | 八个任务分别使用多切点主干、离线前缀树和四路过程分选择，配对回放 S 与 IDAX | [复现](../evaluation/docs/branching.md) · [采样](branching/results/sampling.csv) · [逐组](branching/results/runs.csv) · [配对](branching/results/pairs.csv) |
| [逐组冷启动与工具长尾](latency/results/ACCEPTANCE.md) | 三张慢图、逐组检查、两轮换序，检验基础镜像顺序预读，复算原 96 组的宿主文件缓存及 C/R | [每组原值](latency/results/runs.csv) · [配对](latency/results/pairs.csv) · [八任务补表](latency/results/epcc.csv) · [五系统方案](../evaluation/docs/README.md) |
| [HPDC ’27 论文](hpdc27/results/ACCEPTANCE.md) | 核心洞见、三个机制、适用范围和评测设计 | [论文主线](../docs/design/08-paper-narrative.md) · [评测指导](../evaluation/docs/README.md) · [缓存热度与跨代共享](../evaluation/docs/cache-reuse.md) · [评测与扩展性](../docs/evaluation/README.md#并行扩展性) |
| [目录整理](repository-cleanup/results/ACCEPTANCE.md) | 合并通用复算工具、回归与设计文档，移除退役路径 | [当前命令](../evaluation/checkpoint/README.md#离线复算) · [旧路径和原文](REFERENCES.md) |

## 历史验收与复算

[脚本](standard-kvm/scripts/)用于阶段诊断和读取已有回执。[回归](standard-kvm/tests/)使用[共用校验数据](standard-kvm/results/evidence/)。通用工具按[整图](../evaluation/workloads/runner/README.md)和[检查点](../evaluation/checkpoint/README.md)维护。在仓库根执行下列检查，无需启动 VM。

~~~bash
evaluation/run.sh test
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider \
    evaluation/workloads/tests evaluation/checkpoint/tests evaluation/AgentSandboxBench/tests \
    improvements/standard-kvm/tests improvements/agent-rollout/tests \
    --ignore=evaluation/workloads/tests/test_entrypoint.py \
    --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
~~~

[旧路径和原文](REFERENCES.md) · [目录合并验收](standard-kvm/results/ACCEPTANCE.md#目录合并验收) · [协作约束](../AGENTS.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)
