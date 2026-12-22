# IDAX 优化与测试

当前只维护两个阶段。日常构建与回放从[统一入口](../evaluation/README.md)开始，开关和回退见[生效清单](STATUS.md)。

| 阶段 | 范围 | 进度 |
| --- | --- | --- |
| [standard-kvm](standard-kvm/results/CURRENT.md) | 已完成的 IDAX 优化、标准 KVM 验证、历史对照和回归工具 | 两批文件小图总用时接近 AgentENV。写入、首次启动和双路恢复仍有波动 |
| [agent-rollout](agent-rollout/PLAN.md) | 对照 Xarray、Django 和 Ruff 五张图的时延、内存峰值和内存时间积分 | [单轮初测](agent-rollout/PLAN.md#真实任务初测范围)，无模型等待，每图每臂一次，尚未测量 |

## 已完成的优化

- [当前构建、数据与复算](standard-kvm/results/CURRENT.md)列出上游 A 和标准 KVM 上显式选择的 IDAX 组合。普通 C 的默认策略保持不变。
- [父 VM 等待](standard-kvm/results/PARENT.md)与[恢复和冻结](standard-kvm/results/LIFECYCLE.md)给出机制验证、退化项和测试边界。
- [阶段验收](standard-kvm/results/ACCEPTANCE.md)区分定制宿主 K、同机换核对照和后续 AgentENV 小图。其他早期实验见[证据与复算](standard-kvm/results/EVIDENCE.md)。

## 历史验收与复算

[脚本](standard-kvm/scripts/)用于阶段诊断和读取已有回执。[回归](standard-kvm/tests/)使用[共用校验数据](standard-kvm/results/evidence/)。通用报告已并入 [checkpoint](../evaluation/checkpoint/README.md)。在仓库根执行下列检查，无需启动 VM。

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider \
    improvements/standard-kvm/tests evaluation/workloads/tests evaluation/checkpoint/tests \
    --ignore=evaluation/workloads/tests/test_entrypoint.py \
    --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
~~~

[旧路径和原文](REFERENCES.md) · [目录合并验收](standard-kvm/results/ACCEPTANCE.md#目录合并验收) · [协作约束](../AGENTS.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)
