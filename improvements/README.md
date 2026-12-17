# 优化阶段与验收

[系统开关和实测效果](STATUS.md) · [采样与回放](../evaluation/README.md) · [计划中的旧路径](REFERENCES.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)

| 状态 | 要回答的问题 | 入口 |
| --- | --- | --- |
| 待实施 | 普通 page cache 能否在父退出后由宿主原位持有，进一步免去切点写回 | [page-cache-ownership 原计划](page-cache-ownership/README.md) · [现行代码位置](REFERENCES.md) |
| 有条件通过 | 写回后能否减少 RAM 重复保存，能否减少冻结期间排脏 | [handoff 验收](handoff/results/ACCEPTANCE.md) · [机制](handoff/results/MECHANISMS.md) · [完整成本](handoff/results/RESULTS.md) |
| 已归纳 | 真实工作集是否发生跨分支重读，按需映射与主动交接各有什么成本 | [旧计划原文](performance/README.md) · [保留证据](evidence/README.md) · [选型与取舍](STATUS.md) |
| 整理完成 | 在一套当前入口下保留可复算的验证链 | [目录整理验收](maintenance/results/ACCEPTANCE.md) |

## 下一阶段怎么开始

从 [Django PATR](../evaluation/workloads/README.md) 的 `g0r2 → g1r2 → {g2r0, g2r1}` 开始。两个后继在历史记录中各重读 25 个完整页和 2 个尾页。[这些记录](handoff/results/behavior.md)只能说明有机会，无法证明切点仍有可接管的脏页。`evaluation/run.sh test` 已检查图与片段，无需重新采样。

[W 的诊断入口](../evaluation/checkpoint/README.md)可以提供原路径对照。首轮保持 T、B 关闭，保留自然写回。当前 `suite` 的 TB 组只用于已验收的成本对照。D 的成功页由宿主持有，不能再交给 T 丢弃。旧 GPA 的新后备、复用与 ZERO 覆盖须独立核验。B 会提前排脏，先单独记录自然写回，避免改变可交接页数量。具体阶段与退出条件以[原计划](page-cache-ownership/README.md)为准。

新增的同页身份、撤写、跨进程共享和回滚验证放进 `page-cache-ownership/tests/`。证据和验收写入该阶段 `results/`。原计划保持不变。

后续每阶段一个目录。执行前阅读[项目规则](../AGENTS.md)，结束后把已验证的通用代码归回系统或评测模块，只在此保留阶段特有内容、复算方法和关键数据。
