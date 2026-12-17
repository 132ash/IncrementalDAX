# 项目目录整理验收

2026-12-17 · Codex · 基于 `9ff7608a` 及整理前的本地改动 · [项目规则](../../../AGENTS.md)

**目录整理与测试精简通过。** 日常入口为 `evaluation/run.sh test`。 现有回执从新路径复算结果一致。未改变常规系统策略，未实施 page cache 所有权转换。

## 目的与标准

为[原位交接阶段](../../page-cache-ownership/README.md)保留可运行的真实应用样例、可核验的基线和现有执行计划。要求计划原文不变、评测工具按用途维护、关键结果可复算、已淘汰选型退出当前入口。

## 具体改动

- [评测目录](../../../evaluation/README.md)按输入、采样与回放、切点验证、探针和构建分工。移除已结束的阶段脚本、重复矩阵及旧选型数据，保留仍有依赖的构建适配和回归测试。
- [阶段目录](../../README.md)集中保留关键对照、交接验收和后续计划。用[路径对照](../../REFERENCES.md)承接旧引用，校验器核对计划摘要与引用去向。今后阶段专用的测试、结果和验收随阶段存放。
- [优化清单](../../STATUS.md)区分默认 C、手选对照、显式实验与待实施机制。[工作负载手册](../../../evaluation/workloads/README.md)记录选型、上游采样、冻结与回放。统一[验收模板](../../ACCEPTANCE_TEMPLATE.md)和实验清理规则。

## 验证与效果

在本机现有安装上离线验证。对照为整理前文件和已完成批次，未启动 VM、在线采样或重跑计时。本次没有新的性能收益估计，真实应用的成本、样本量和局限见[交接验收](../../handoff/results/ACCEPTANCE.md)。

| 验收项 | 整理结果 |
| --- | --- |
| 计划保护 | 14 份计划与整理前备份的 SHA-256 一致。`evaluation/optimization/` 由 198 个文件收敛为两份保留原址的只读计划 |
| 输入和构建 | 三张完整图、两条诊断片段与两条成本片段通过校验。锁定检查覆盖 60 个文件，A 解析为 `002da4204b68`，S、M、C 为 `6be21be02761` |
| 结果复算 | 从本机 `/data/idax-opt19-next` 和 `/data/idax-opt17` 分别复算交接与重读数据。[25 张结果表](../../handoff/results/)逐字节一致，`pages.csv.gz` 解压后比较 |
| 回归 | 精简前 604 项和 420 项子测试。精简后 169 项和 21 项子测试通过，日常选其中 10 项 |
| 清理 | 过期缓存、构建中间件和闲置运行层等共释放约 61.1 GiB。该值只衡量本机磁盘清理 |

## 测试精简与目录合并

原先用 pytest 递归扫描 `evaluation` 和 `IDAX_sandbox/tests`。其中 436 项来自早期导入的 AgentSandboxBench，覆盖旧外部任务、并发调度器、统计矩阵和报告兼容。参数组合会展开成多项，`unittest.subTest` 还会单列子测试。这些数字统计的是离线断言用例，不能用来计算应用回放次数。

| 覆盖范围 | 原有项数 | 当前项数 | 取舍 |
| --- | ---: | ---: | --- |
| [AgentSandboxBench](../../../evaluation/AgentSandboxBench/tests/) | 436 | 53 | 清除独立任务注册表和旧调度、报表测试。保留服务隔离、冷启动、镜像身份、FLUSH、资源上限、取消和清理。镜像准备用例改用当前的 `host.ready` |
| [应用采样与回放](../../../evaluation/workloads/tests/) | 84 | 32 | 合并原 rollout 的 62 项和 workloads 的 22 项。移除旧事件回放器、矩阵和离线任务夹具。保留反馈与预算、冻结、分叉、根盘读写和 DAX / RAM 来源 |
| [保存与恢复](../../../evaluation/checkpoint/tests/) | 69 | 57 | 保留片段与开关、父退出、恢复版本、写回、损坏记录、页层及成本核对。页探针归入 [checkpoint/probes](../../../evaluation/checkpoint/probes/README.md) |
| [上一阶段专用检查](../../handoff/tests/) | 0 | 12 | 从 checkpoint 移来历史重读归档与发布表核账，复算代码见 [handoff/scripts](../../handoff/scripts/) |
| 沙箱构建与重连、Shale 独立存储 | 15 | 15 | 保留原有独立回归 |
| **全部** | **604** | **169** | 减少 435 项，约 72%。子测试另计 |

**验证方法与结果。** 在仓库根执行 `evaluation/run.sh test`，10 项通过，单次用时 0.53 秒。该命令已包含图检查。另分批检查其余 159 项，覆盖改动涉及的模块。测试数量按现行目录统计，表内前后位置发生过迁移。分类明细不能用来单独推算删掉了多少项。

[工作负载执行器](../../../evaluation/workloads/runner/README.md)统一采样与整图回放。[切点测量](../../../evaluation/checkpoint/README.md)复用该执行器。旧回执从新路径[复算](../../handoff/results/MEASUREMENTS.md)得到 25 张相同的数据表。构建锁、各命令所需模块导入、14 份计划摘要、链接、脚本语法与 `git diff --check` 通过。运行参数、冻结图和原始批次保持不变。

后续只在改动跨模块时扩展检查。下面列出本轮回归的完整范围，日常无需与关键检查连跑。

~~~bash
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation IDAX_sandbox/tests improvements/handoff/tests
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
git diff --check
~~~

## 未覆盖项与后续优化

- 本轮只检查现有构建和离线回执。未重新运行在线采样、实机回放或故障注入。旧矩阵的命令和 Python 导入路径不再兼容，当前命令见[评测入口](../../../evaluation/README.md)。
- 原计划中的旧链接保留原文。查现行文件请用路径对照，查已移除的历史材料需要本地保留相应 Git 历史。
- 当前安装可解析。重新生成 Firecracker 的 `memory.rs` 时，`private_file` 与定向丢弃补丁存在冲突，未验证从空目录重建。下次更换 VMM 构建前须解决冲突并验证 ZERO 恢复安全性。诊断模块按需[重新构建](../../../evaluation/setup/README.md)。
- 现有 T 仍依赖写回和 DAX 安装。下一阶段先用 Django 片段验证真实重读页的身份、父退出后的持有和回退，再按原计划决定何时扩展至 Ruff 及成本验证。

## 清理边界

清理前核对运行状态和引用，移除已结束批次的临时导出、废弃采样缓存与失效运行层。保留仍依赖的镜像、构建、工具环境、独立文件系统测量和外部复算回执。`idaxfs/results/maintenance` 属于其他用户，未清理。本次迁移的临时脚本和复算表已清理。仓库外保留整理前的源码、文档及小型数据备份，不含已删除的忽略目录和大型运行缓存。
