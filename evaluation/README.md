# 实验入口

[主实验 test1-e2e](test1-e2e/README.md) 的新批按 BPO → PaTR → TVCache 复用同题真实轨迹。由 [Codex 分析工具读写并设计三图](../improvements/current/SAMPLING_DESIGN.md)，C4 在登记时指定 [`--pilot c4 --codex-design`](workloads/SAMPLING.md#c4-逐次决定与续采)。每题冻结三图，每图 S、D、I 各冷启一次，共 9 次整图计时。采样和回放每台 VM 1 vCPU、4 GiB，每波最多四台。

[当前进度](test1-e2e/ACCEPTANCE.md) · [先用 BPO 选题](test1-e2e/NEXT.md) · [实采轨迹和冻结图](workloads/trajectories/README.md) · [采样与冻结](workloads/SAMPLING.md) · [TVCache 分叉规则](workloads/TVCACHE.md) · [系统回放](workloads/REPLAY.md)

[默认 IDAX 配置](setup/README.md#idax-默认配置)采用 `standard-kvm-batched-report`。见 [C4 末波验收](test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)和[默认独立回放](workloads/REPLAY.md#idax-独立回放)。原正式三组保持登记时的同版内核。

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
