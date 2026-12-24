# IDAX 优化与测试

这里保留阶段计划、特定批次的核验逻辑、证据和验收。日常构建与回放从[统一入口](../evaluation/README.md)开始，开关和回退见[生效清单](STATUS.md)。

| 阶段 | 工作范围 | 证据与复算 |
| --- | --- | --- |
| [标准 KVM](standard-kvm/results/ACCEPTANCE.md) | 定制宿主基线、同机换核、上游对照与小图优化 | [当前组合](standard-kvm/results/CURRENT.md) · [父 VM 等待](standard-kvm/results/PARENT.md) · [恢复和冻结](standard-kvm/results/LIFECYCLE.md) · [早期实验](standard-kvm/results/EVIDENCE.md) |
| [真实 Agent 回放](agent-rollout/results/ACCEPTANCE.md) | 按[原计划](agent-rollout/PLAN.md)完成 Xarray、Django 和 Ruff 的五对单轮初测 | [逐图数据与复算](agent-rollout/results/REPRODUCE.md) · [封层、交接与压实](hpdc27/results/ACCEPTANCE.md#五图机制复核) |
| [HPDC ’27 论文](hpdc27/results/ACCEPTANCE.md) | 核心洞见、三个机制和适用范围 | [论文主线](../docs/design/08-paper-narrative.md) · [评测与扩展性](../docs/evaluation/README.md#并行扩展性) |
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
