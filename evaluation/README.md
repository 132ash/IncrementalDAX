# 实验入口

[主实验 test1-e2e](test1-e2e/README.md) 使用 Maven / Log4j2 作为第一个完整实例。三种策略分别采集，BPO 和 PaTR 保留实采图。TVCache 保留原图、准备阶段受控树和[早晚均分叉的八路树](test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)。每批三组系统共用该批冻结输入。

在仓库根运行下面的命令。第一个命令只用 Python 标准库检查仓内数据，第二个运行冒烟测试，第三个核对历史图集和检查点片段。

~~~bash
evaluation/run.sh e2e verify maven
evaluation/run.sh test
evaluation/run.sh check
~~~

按改动选一组[离线检查](workloads/README.md#测试分工)。改 VM 规格用 `evaluation/run.sh test guest`，改公共采样、构图或回放用 `evaluation/run.sh test rollout`。只改一个任务时用 `test c4` 或 `test maven`。历史回归和全量检查按需运行。

| 要完成的工作 | 入口 |
| --- | --- |
| 查本次内存收益、首差和覆盖限制 | [分析](test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md) · [数据](test1-e2e/maven/batches/tdBcsxQa/rollout/) · [迁移验收](test1-e2e/ACCEPTANCE.md) |
| 准备镜像和主机 | [setup](setup/README.md) · [上游 A 与系统组的制备](setup/experiment/prepare.py) |
| 登记任务、采集并冻结 | [工作负载](workloads/README.md) · [采样与离线构图](workloads/SAMPLING.md) |
| 用冻结包启动系统实验 | [无模型回放](workloads/REPLAY.md#执行) · [统一命令](run.sh) |
| 判断分叉后是否消除了文件页副本 | [checkpoint](checkpoint/README.md) · [逐页配对](checkpoint/rollout/OBSERVATIONS.md) |
| 选下一项验证 | [后续方向](test1-e2e/NEXT.md) |
| 复查历史实验 | [归档索引](archive/README.md) · [旧版命令](archive/COMMANDS.md) |

## 新实验放在哪里

后续实验在 evaluation 下开展。同一问题的新任务沿用 test1-e2e 的协议和公共入口，按[目录约束](test1-e2e/AGENTS.md)分开维护[Maven](test1-e2e/maven/README.md)和[C4](test1-e2e/c4/README.md)的脚本、测试和批次数据。问题、对照或计量方法独立时，另建实验目录，写清输入身份、运行方式、分析、验收与下一步。公共逻辑放在 workloads、setup、checkpoint，各实验目录只维护编排和结果解释。

实验机使用仓外私有目录保存原始回执、冻结图、镜像及运行层。仓内保留可核对的摘要和小表。已确定的[采样设计](../improvements/current/SAMPLING_DESIGN.md)与[系统对照设计](../improvements/current/ADJUSTMENTS.md)沿用原路径。历史图集和阶段记录可通过归档索引查找。
