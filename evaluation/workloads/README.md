# 工作负载、采样和回放

各任务在自然图冻结后、系统对照前执行 [TVCache 结构检查和前缀调整](TVCACHE.md)。除多层分叉外，还要核对求解进度和后继行动。Maven 提供[早晚分叉的八路实例](SAMPLING.md#从准备到交付的八路分叉)。

[主实验](../test1-e2e/README.md) · [Maven 实例](../test1-e2e/maven/README.md) · [C4 实例](../test1-e2e/c4/README.md) · [采集与冻结](SAMPLING.md) · [无模型回放](REPLAY.md) · [历史图集](../archive/workloads/README.md)

新 rollout 采样与回放固定为每台 VM 1 vCPU、4 GiB。回放[不模拟模型等待](REPLAY.md#模型等待与单机规格)。历史输入和回执保留当时规格。

## 公共实现

| 目录 | 职责 |
| --- | --- |
| [common/sampling](common/sampling/) | EPCC 客户端、全局并发限制、分支历史、策略、用量和采样回执 |
| [common/graphs](common/graphs/) | 登记、来源审计、精确前缀合并、整批冻结和独跑投影 |
| [common/replay](common/replay/) | 反馈一致性、三组调度、独跑计时和回执复算 |
| [runner](runner/README.md) | VM 执行、父退出、保存与恢复、隔离和释放证据 |
| [inputs.py](inputs.py)、[common/contracts.py](common/contracts.py)、[isolation.py](isolation.py) | 固定镜像与输入、拼装题面和终验、隔离客户端与离线审计 |
| [tests](tests/) | 公共协议和回放回归。任务特有用例随各自目录维护 |

## 测试分工

从仓库根按改动选择一条命令。各组都离线执行，模型响应使用本地夹具。`test rollout` 已包含冒烟和规格检查。单个任务和公共协议的检查部分重叠，按实际风险补充遗漏的用例。

| 改动范围 | 命令 | 核对内容 |
| --- | --- | --- |
| 评测入口 | `evaluation/run.sh test` | 持久 shell、原生工具调用、工具中断、前缀树、登记、快照释放 |
| VM 规格 | `evaluation/run.sh test guest` | 登记与采样、回放读取同一输入，恢复时拒绝漂移，历史批只读 |
| 公共 rollout | `evaluation/run.sh test rollout` | Maven 三策略、C4 工程分叉、冻结去除模型等待、拒绝重复派发、首差停查和清缓存边界 |
| C4 | `evaluation/run.sh test c4` | 三图和单图的采集与冻结、脚本切点、隔离和产物上限 |
| Maven | `evaluation/run.sh test maven` | 三图和单图的采集与冻结、交付、调度与受控前缀树 |
| 历史机制 | `evaluation/run.sh test history` | [归档](../archive/README.md#历史回归)和阶段目录保留的正确性、成本计量与页归因检查 |

只复核已发布的 Maven 数据用 `evaluation/run.sh e2e verify maven`。明确需要全量检查时才用 `evaluation/run.sh test all`，它递归收集 evaluation 与 improvements。局部修改也可以直接指定下表中的单个文件或 pytest 用例。

~~~bash
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider --import-mode=importlib evaluation/workloads/tests/replay
~~~

| 范围 | 入口 |
| --- | --- |
| 客户端协议、队列、批次登记、停查与恢复 | [tests/sampling](tests/sampling/) |
| 三策略调度、来源审核、前缀合并和冻结 | [tests/graphs](tests/graphs/) |
| 反馈一致性、首差、独跑与释放 | [tests/replay](tests/replay/) |
| 构建选择、读写策略、运行证据和计量 | [tests/runner](tests/runner/) |
| 多任务命令路由与图集选择 | [test_entrypoint.py](tests/test_entrypoint.py) |
| 单个任务的工具、产物和终验 | [Maven](tasks/maven/tests/) · [C4](tasks/c4/tests/) · [Django](tasks/django/tests/) · [Ruff](tasks/ruff/tests/) · [Xarray](tasks/xarray/tests/) |
| 历史受控图、旧采样器和 Codex 账本 | [归档回归](../archive/workloads/tests/) |

公共回执与轨迹模拟放在 [epcc_fixtures.py](tests/epcc_fixtures.py)、[fixtures.py](tests/fixtures.py) 和 [sampling/batch.py](tests/sampling/batch.py)，命令调用共用 [cli.py](tests/cli.py)。[四台 VM 的故障注入](tests/sampling/review_vm.py)需要单独制备，pytest 不会启动它。

## 任务目录

每个任务有独立目录，开放式任务用 `contract.py` 定义题面、产物和终验。新增任务时核对输入和协议摘要，任务特例在所属目录实现，再由公共接口登记，避免复制采样器和执行器。

| 任务 | 实例和检查 |
| --- | --- |
| [Maven](tasks/maven/README.md) | 离线编译 Log4j2，交付分级日志脚本，含多深度 TVCache 变换 |
| [C4](tasks/c4/contract.py) | 压缩与原地解压，核对文件和内容 |
| [SQLite](tasks/sqlite/contract.py) | 数据库分析交付 |
| [HF](tasks/hf/contract.py) | 使用离线 DistilBERT 分类 |
| [Tokens](tasks/tokens/contract.py) | 在本地数据中检索指定内容 |
| [Retail](tasks/retail/contract.py) | 分析 DuckDB 数据 |
| [Django](tasks/django/contract.py)、[Xarray](tasks/xarray/contract.py) | 修复源码并交付能独立运行的回归检查 |
| [Ruff](tasks/ruff/) | 历史任务与镜像构建，不在八题登记范围内 |

## 开放式 rollout

[采样设计](../../improvements/current/SAMPLING_DESIGN.md)和[八题交付接口](SAMPLING.md)独立于下方历史图集。登记命令为 `evaluation/run.sh rollout "$B" register`。范围只在登记时选择，采样、离线核验、冻结和回放共用同一份清单。

| 选项 | 采样范围 | 用途 |
| --- | --- | --- |
| [`--pilot c4-fork` 或 `--pilot maven-fork`](SAMPLING.md#单图工程验证) | 单切点 BPO，1 项 | C4 首份非空交付脚本或 Maven 首次构建后保存，恢复两路。[同图两次 S 回放](REPLAY.md#单图工程回放)只验正确性 |
| `--pilot maven` 或 `--pilot c4` | 单题 3 项 | 依次采集 TVCache、BPO、PaTR，全部核账后冻结。按[三组对照](REPLAY.md#正式系统对照)执行 |
| 省略 | 八题 24 项 | 另开正式全量批，不混用试点或工程样本 |

新批统一使用 [native-rollout-v2](SAMPLING.md#响应和动作怎样核验)，EPCC `deepseek-v4-flash` 开启思考，请求 `high`。每次只接受一个原生 `shell_decision`。只有宿主采样客户端持有密钥。全部范围共用[持久 Bash 防护](SAMPLING.md#持久-bash-的边界)、[未执行决策的自动复核](SAMPLING.md#回执异常时怎样处理)和[工具反馈比较](REPLAY.md#反馈一致性)。[单路检查](SAMPLING.md#单路-maven-验证)不能用于构图。仅新登记的 [Maven 三图](SAMPLING.md#maven-三策略)使用 `maven-frontier-v1`，覆盖分路建议、多切点选择和单胜者 PaTR。C4 三图及全量仍采用原调度。原批核验后可按[多深度受控前缀](SAMPLING.md#从同批-tvcache-构造多深度受控前缀)重建 Maven TVCache，单列原始共享与受控共享，BPO 和 PaTR 字节不变。[本轮回放包](REPLAY.md#maven-三图回放的附加核对)还带有单独的 JVM 诊断字段和 PaTR 根盘容量核对记录。

核账时关注 `stability.csv` 标出的操作。[工程环境差异](REPLAY.md#工程批的环境差异)可用 `rollout "$B" tool-diagnostics` 在离线环境另行导出并验证，原始冻结图保持不变。

旧版 Maven 工程图还支持两种显式离线比较。用 `rollout "$B" log4j` 单列 [Log4j 调试时钟](REPLAY.md#log4j-调试时钟)，用 `rollout "$B" maven-diagnostics` 再核对[编译警告换序](REPLAY.md#maven-编译警告)。两者都复核原清单、完整轨迹与原图，分别生成独立目录，保留原始失败。
