# 实验入口

[测试进度与当前数据](test1-e2e/ACCEPTANCE.md) · [为什么切换评测方式](test1-e2e/README.md#为什么换成开放式采样) · [先用 BPO 选题](test1-e2e/NEXT.md) · [实采轨迹和冻结图](workloads/trajectories/README.md)

**当前问题。** 当多个分支持续使用父代生成的文件时，IDAX 比保留父 RAM 和基底共享的 TrEnv-X 同栈代理 S 还能省多少内存，保存、恢复和工具执行要付出多少时延？D 在 S 上增加保存时清缓存，用来检验简单清除能达到何种效果。见[三个对照的含义](test1-e2e/README.md#怎样判断-idax-的优势)。

**执行方式。** 先用上游 A 采集真实 BPO，找有多路同版共读、较长后续工作与局部改写的任务。入选后按同题同批补齐 PaTR、TVCache。Codex 读完整路径和逐工具读写后指定分叉。冻结前核对真实父链和终验，冻结后各系统独立建立快照、执行相同工具，去掉模型等待。单题每图 S、D、I 各一次，计划九次。详见[在线采样](workloads/SAMPLING.md#登记和在线采样)、[TVCache 分叉规则](workloads/TVCACHE.md)和[离线回放](workloads/REPLAY.md#正式系统对照)。

**构建范围。** [默认 IDAX](setup/README.md#idax-默认配置)采用 `standard-kvm-batched-report`。现有 [`idax-prepare c4`](workloads/REPLAY.md#idax-独立回放)只测指定 C4 BPO 的 I，[`prepare c4`](workloads/REPLAY.md#执行)锁定旧 clear 三组。新默认版的完整同内核 S、D、I 对照尚未完成。历史[五系统方案](docs/README.md)和受控图数据独立查阅。

在仓库根运行下面的命令。前三个命令只用 Python 标准库检查仓内数据，后两个分别运行冒烟测试和核对历史图集与检查点片段。

~~~bash
evaluation/run.sh corpus verify
evaluation/run.sh e2e verify maven
evaluation/run.sh e2e verify c4
evaluation/run.sh test
evaluation/run.sh check
~~~

按改动选一组[离线检查](workloads/README.md#测试分工)。改 VM 规格用 `evaluation/run.sh test guest`，改公共采样、构图或回放用 `evaluation/run.sh test rollout`。只改一个任务时用 `test c4` 或 `test maven`。历史回归和全量检查按需运行。

| 要完成的工作 | 入口 |
| --- | --- |
| 复核 C4 三图及首差 | [40N9xYUg 分析](test1-e2e/c4/batches/40N9xYUg/ANALYSIS.md) · [3/9 组验收](test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md) · [公开表](test1-e2e/c4/batches/40N9xYUg/rollout/) |
| 验证共享源读取 | [双分支页验证](../improvements/shared-reads/results/ACCEPTANCE.md) · [C4 无探针单组对照](test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md) |
| 验证 DAX 预读 | [双分支、混合页与私有扫描](../improvements/dax-readahead/results/ACCEPTANCE.md) · [无探针 C4 BPO 对照](test1-e2e/c4/batches/n8FhoSpj/ACCEPTANCE.md) |
| 隔离自动预读影响 | [保留共享读取、恢复原生预读](test1-e2e/c4/batches/xYcqxhTg/ACCEPTANCE.md) · [封存层与 RAM 驻留](test1-e2e/c4/batches/xYcqxhTg/rollout/backing.csv) |
| 验证顺序读取回收 | [适用范围](../improvements/dax-readahead/FOLLOWUP.md) · [C4 BPO 复测](test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md) |
| 复核已完成的 Maven 实验 | [早晚分叉八路树](test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md) · [三图分析](test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md) · [数据](test1-e2e/maven/batches/tdBcsxQa/rollout/) · [迁移验收](archive/test1-e2e.md) |
| 准备镜像和主机 | [setup](setup/README.md) · [上游 A 与系统组的制备](setup/experiment/prepare.py) |
| 核对现存轨迹或导出输入 | [逐工具序列与四种导出组合](workloads/trajectories/README.md) · [图和批次摘要](workloads/trajectories/index.csv) |
| 登记任务、采集并冻结 | [工作负载](workloads/README.md) · [采样与离线构图](workloads/SAMPLING.md) |
| 用冻结包启动系统实验 | [无模型回放](workloads/REPLAY.md#执行) · [统一命令](run.sh) |
| 复算历史批次的文件页副本 | [checkpoint](checkpoint/README.md) · [逐页配对](checkpoint/rollout/OBSERVATIONS.md) |
| 复查历史实验 | [归档索引](archive/README.md) · [旧版命令](archive/COMMANDS.md) |

## 新实验放在哪里

后续实验在 evaluation 下开展。同一问题的新任务沿用 test1-e2e 的协议和公共入口，按[目录约束](test1-e2e/AGENTS.md)分开维护[Maven](test1-e2e/maven/README.md)和[C4](test1-e2e/c4/README.md)的脚本、测试和批次数据。问题、对照或计量方法独立时，另建实验目录，写清输入身份、运行方式、分析、验收与下一步。公共逻辑放在 workloads、setup、checkpoint，各实验目录只维护编排和结果解释。

实验机使用仓外私有目录保存原始回执、镜像及运行层。通过核验的[采样序列](workloads/trajectories/README.md)和[冻结图](workloads/graphs/README.md)按任务、来源批次存放。仓内只发布去除终端输出的工具序列。结果表与输入分开归档。已确定的[采样设计](../improvements/current/SAMPLING_DESIGN.md)与[系统对照设计](../improvements/current/ADJUSTMENTS.md)沿用原路径。历史图集和阶段记录可通过归档索引查找。
