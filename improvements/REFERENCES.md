# 原文和数据回查

当前选择见[开关清单](STATUS.md)，新实验从[真实任务方案](agent-rollout/PLAN.md)进入。已完成批次的原始回执留在各自私有目录。按原相对路径在 `b6b229e6` 查看本次整理前的文件。需要同时查看更早移出的图表、分段计时和交付清单时，使用完整快照 `9838113c`。

~~~bash
git ls-tree -r --name-only 9838113c -- improvements/standard-kvm/results/
git show 9838113c:improvements/standard-kvm/results/sprint/measurements.csv
git show 9838113c:improvements/unpatched-host/results/ept.csv
~~~

## 已结束的计划

[阶段索引](README.md#历史验收与复算)保留各轮结果、失败原因和复算入口。以下七个阶段的旧计划可按原路径从 `08c506f9` 读取。

| 阶段 | 原文件 |
| --- | --- |
| `file-lifecycle`、`version-reclamation`、`shale-comparison`、`unpatched-host` | 各自的 `PLAN.md` |
| `post-fork-sharing` | `PLAN.md`、`EXPLORATION.md` |
| `history-reuse` | `PLAN.md`、`EXPLORATION.md`、`OPTIMIZATION.md` |
| `standard-kvm` | `PLAN.md`、`BOOT.md`、`OPTIMIZATION.md` |

~~~bash
git show 08c506f9:improvements/standard-kvm/OPTIMIZATION.md
git show 08c506f9:improvements/history-reuse/EXPLORATION.md
~~~

## 只读计划的引用位置

计划保留制定当时的文本。两份以 README 承载的计划移到仓库根 `improvements/` 后，部分原始相对链接从当前位置直接点击会失效。阅读计划时请用下表定位对应材料。

[延迟块绑定](late-block-binding/PLAN.md)仍是待验证的设想，未纳入当前组合。保留[原页交接](page-cache-ownership/README.md)与[历史工作集](performance/README.md)的只读原文。

### 原页交接计划

| 原文中的引用 | 当前文件 |
| --- | --- |
| opt19 后续验收、原页接管分析 | [验收](handoff/results/ACCEPTANCE.md) · [交接边界](handoff/README.md) |
| 两条应用路径、Django 生成物、同时读取与局部写 | [裁剪与核验](../evaluation/checkpoint/run.py) · [原始冻结图](../evaluation/workloads/graphs/) |
| 历史修改、重读和覆盖上限 | [改写](handoff/results/behavior_branches.csv) · [后继访问](handoff/results/behavior_rereads.csv) · [口径](handoff/results/behavior.md) |
| 捕获、只读来源和原页摘除 | [broker](../IDAX_sandbox/src/agentenv/broker_capture.rs) · [Firecracker](../IDAX_sandbox/src/firecracker/idax.rs) · [guest](../idaxfs/linux/idax/native_cache.c) |
| 宿主实验与源码锁 | [嵌套宿主](../IDAX_sandbox/scripts/lab.py) · [来源版本](../IDAX_sandbox/config/sources.lock.json) |
| 计量口径和上阶段计划 | [计量与复算](handoff/results/MEASUREMENTS.md) · [原计划](../evaluation/optimization/opt19/NEXT_PLAN.md) |

## 评测工具迁移

原 `evaluation/rollout` 中的现行执行器已合入 [workloads/runner](../evaluation/workloads/runner/README.md)。原 `evaluation/probes` 已并入 [checkpoint/probes](../evaluation/checkpoint/probes/README.md)。旧事件回放器和任务矩阵只在历史提交中保留。当前日常检查用 `evaluation/run.sh test`。

## 历史计划

- [长程分叉计划](performance/README.md)和[选型计划](../evaluation/optimization/README.md)中旧搜索、采样与多轮评测的现行替代见[采样说明](../evaluation/workloads/README.md)、[公共执行器](../evaluation/workloads/runner/README.md)和[关键对照](evidence/README.md)。PDF.js、Cython 的扩展搜索与 HF 批次已退出当前矩阵。
- [opt19 计划](../evaluation/optimization/opt19/NEXT_PLAN.md)中的 `opt17/results/graphs` 已归入 [workloads/graphs](../evaluation/workloads/graphs/)。旧页事件定义见 [probes](../evaluation/checkpoint/probes/README.md)，[扇区观测](../evaluation/setup/sectors.c)与[冻结探针](../evaluation/setup/next_io.c)保留在构建目录。开关取舍见 [STATUS](STATUS.md)。
- 已精简的实验只保留[关键表及取舍](evidence/README.md)。旧脚本与原始时间序列不作为当前入口。原来已提交的旧资料可用 `git show 9ff7608a:仓库相对路径` 查阅。尚未进入 Git 的旧试验不能用该命令恢复。

[只读清单](plan_paths.json)保存既有计划的 SHA-256、原始基准目录和迁移路径。`idaxfs/scripts/check_layout.py` 会核对计划内容、当前目标和可在历史提交中查到的旧文件。新计划原文与结果分开。
