# 开放式任务的交付接口与核验

使用[既有的八份固定输入](../../evaluation/workloads/inputs.py)。每题在对应镜像的原始工作目录启动。[题面与检查命令](../../evaluation/workloads/tasks/rollout/__init__.py)只依赖任务名，兄弟分支使用同一份。交付接口约定最终如何调用程序或读取报告，工作过程中可直接用原输入、建索引或生成中间表示。模型能看到自己的工具反馈和已返回的过程分。下表的检查样本及预期值不进入题面。

| 任务 | 交付要求 | 如何检查 |
| --- | --- | --- |
| [Maven](../../evaluation/workloads/tasks/rollout/packaging.py) | 离线从 Log4j2 工程源码构建 API、Core。在工程根提供 `bash smoke.sh LEVEL ID`，用日志调用做参数替换。 | 检查脚本语法、INFO 42 仅输出一行、DEBUG b007 输出两行，核对逐字节内容、尾换行、退出码及空 stderr。 |
| [C4](../../evaluation/workloads/tasks/rollout/packaging.py) | 在 `/app` 交付 `python3 compress.py INPUT OUTPUT` 与 `python3 decompress.py OUTPUT`，按原文件名与内容原地恢复。 | 枚举压缩目录，拒绝符号链接、非常规项、每级超过 30 项或任何文件超过 15 MiB。过程分用 33 个小文件，含空文件。终验用原始 9,898 个文件做一次往返，核对[整树摘要](../../evaluation/workloads/tasks/c4.py)。压缩输出放独立临时目录。 |
| [DistilBERT](../../evaluation/workloads/tasks/rollout/data.py) | `/app/classify.py` 用本地 SST-2 权重离线完成 CPU 分类。标准输入为影评 JSON 数组，标准输出为同序整数标签。 | 一批五条，含两条结尾表明情感的影评和一条重复输入。严格区分布尔和整数。只验这批预测，资源约束在真实回放中检查。 |
| [Tokens](../../evaluation/workloads/tasks/rollout/data.py) | `/app/search.py` 按零起算的 Parquet 行号、UTF-8 字节偏移和长度读取参考答案片段，返回每条查询在全部回答中精确命中的行号升序去重表。 | 16 个固定查询，三次空结果，另含多行命中、异题命中与起始点落在多字节字符内部的情况。漏项、多项、重复与错序均扣分。 |
| [Retail](../../evaluation/workloads/tasks/rollout/data.py) | 在 `/app/dbt_models_duckdb` 交付 `quality.json`。按 schema 和表名报告全部用户基础表行数及每列 SQL NULL 数。 | 核对 20 个 schema、803 张表、10,744 列、884,088 行和 955,479 个 NULL。还须匹配规范化报告摘要，以防总数相同但逐列结果错误。 |
| [SQLite](../../evaluation/workloads/tasks/rollout/data.py) | 在 `/workspace` 交付 `python3 forecast.py` 和一次输出 `backtest.json`。用历史赛季与赛前信息预测 2015/2016 赛季的比赛胜平负。 | 独立查询源库按 ID 核对 3,326 场比赛的覆盖、次序和标签类型，重算正确场数并重跑 CLI 比对报告。评分衡量交付完整性，未设最低胜率。 |
| [Django](../../evaluation/workloads/tasks/rollout/repairs.py) | 在 `/testbed` 修复 #16819，保留工作树和 `regression.py`。 | 核验八项迁移行为，含正确抵消、模型及索引名大小写、无关操作、屏障和反序。运行提交的回归。 |
| [Xarray](../../evaluation/workloads/tasks/rollout/repairs.py) | 在 `/testbed` 修复 #6992，保留工作树和 `regression.py`。 | 核验六项坐标行为，覆盖简单索引、数据变量、辅助坐标、多层索引与部分删除。运行提交的回归。 |

各项布尔判据通过得一分，全部通过才记交付检查通过。未提交、脚本报错和部分通过均保留。检查器在子 shell 中切回原工作目录。PaTR 过程检查与终验分开计，C4 另有轻量过程输入。评分、交付摘要与终验都不会算入自主 TOOL。Django 和 Xarray 直接对当前工作树运行[已有行为用例](../../evaluation/workloads/tasks/agent_code.py)，不从 HEAD 重写文件。

交付摘要只覆盖约定入口或报告。代码任务还包括相对 HEAD 的已跟踪 Python 差异。未纳入未跟踪的其他辅助文件或生成的二进制依赖。程序实际使用的库、权重、预测时有无偷看赛果、修复前是否真实复现，仍需结合原命令与反馈检查。举例来说，Maven 的脚本检查可以判别输出是否正确，无法独立证明该日志来自源码构建。交付检查也不能替代完整上游测试。

## 复核固定期望

校验器以离线输入摘要为前提。Tokens、Retail 的期望按以下方法在对应输入上重建，平时打分无需另行扫描全库。

- **Tokens** 的 [PROBES](../../evaluation/workloads/tasks/rollout/data.py) 仅保留查询坐标和行号。按文件顺序读取 1,000 行，对参考列 `ground_truth_solution` 先 UTF-8 编码再切片。逐行在 `(deepseek_reasoning + "\n" + deepseek_solution).encode()` 中按字节直接搜索，依次列出所有包含该片段的行号。
- **Retail** 用只读 DuckDB 枚举 `SELECT schema_name, table_name FROM duckdb_tables() WHERE NOT internal`。按原列名逐列计算 `count(*) - count(column)`。按 `report[schema][table] = {"rows": count, "nulls": {column: missing, ...}}` 汇总。对 `json.dumps(report, sort_keys=True).encode()` 求 SHA-256，须等于同文件的 `PROFILE`。
- 本次从本地 registry 校验镜像 manifest 与相关层摘要后，在宿主用临时提取的同一份 Parquet、DuckDB 与 SQLite 文件核对三题检查器。Tokens 的 16 个查询与逐行搜索一致，Retail 全量重算相符，SQLite 用全部预测主胜的测试样例重算得到 1,459 场正确。这些是检查器测试，不能当作模型采样或系统性能。临时数据与依赖已删除。

## 采样入口与范围

[执行约束](../current/ADJUSTMENTS.md#epcc-采样与离线构图) · [进度与卡点](../current/PROGRESS.md) · [回放与复算](REPLAY.md)

[登记表](../../evaluation/workloads/rollout_inventory.py)按 Maven、C4、SQLite、DistilBERT、Tokens、Retail、Django、Xarray 排序，每题依次运行 TVCache、BPO、PaTR。八题三策略单独开批。所有决策统一使用 [EPCC 客户端](../../evaluation/workloads/flash.py)的 `deepseek-v4-flash`，显式开启思考并请求 `high`。不设 token、决策次数、工具次数、轨迹总时长或费用上限。单次 HTTP 请求超时 300 秒，单条工具命令超时 900 秒。服务自身的上下文、配额与限流仍然有效。

### 登记和在线采样

从仓库根目录运行。宿主需要免交互 sudo、bubblewrap、NUMA 0、CPU 8 至 54 的偶数核、KVM、ublk、上游 A 构建和本地只读镜像仓库。通过宿主环境提供 `EPCC_API_KEY`，不要在命令行写入值。若已有同条件登记和通过核验的探测，直接将 `B` 指向该批次，跳过创建目录和新探测。

~~~bash
set -eu
umask 077
unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
B=$(mktemp -d /var/tmp/idax-flash-XXXXXXXX)
evaluation/run.sh rollout "$B" register
evaluation/run.sh rollout "$B" probe
~~~

登记锁定输入、镜像、题面、接口、阶段判据和请求配置。`probe` 核验计价目录、返回型号 `deepseek-flash`、思考证据、唯一动作及用量。只接受 `inspect` 加 `pwd`，不执行。已有同批回执只复核。服务未回显强度时，保留请求参数和推理用量，回显字段留空。

~~~bash
set -eu
setfacl -m u:root:--x "$B"
if ! sudo -n test -f "$B/upstream/target.json"; then
    sudo -n evaluation/run.sh init "$B/upstream"
fi
evaluation/run.sh rollout "$B" sample
~~~

目录仅为降权后的 ublk 服务增加 root 穿越权限。采集器在制备时移除模型凭据，只将 EPCC 密钥传给宿主采样客户端。每个 A 实例使用 2 vCPU 和 8 GiB。AgentENV 与 guest 在独立网络命名空间中运行，只中继本地镜像仓库。宿主一次采一图，分支与重试共用四个在途请求槽位。临时错误触发全队列退避，同一决策含首发最多五次。回执缺失、截断、思考证据不足、模型或强度不符、多动作、鉴权或额度异常均停查。未经核验的动作不得进入 shell。

[调度器](../../evaluation/workloads/rollout.py)向模型展示本路和祖先的命令、实际反馈及已有过程分。单次反馈可见 12,288 字节，超长时保留首尾并标记截断。让模型自行复现、实现、排错和验证，保留零工具提交、失败和退化图。每条命令只在对应 VM 的持久 shell 中执行，思考原文不进入历史。

- **TVCache** 先完成两条独立路径，后六路只在已有操作和反馈与前缀一致时可选用下一条原命令。八路分别运行到显式提交。
- **BPO** 主干前三次 `attempt` 后若紧接 `inspect` 或 `prepare`，在该动作完成后保存。跳过的切点不补。每个实际切点派生两路，分别运行到提交。
- **PaTR** 前三代在本代首次 `attempt` 得到反馈或提交后评分。全波评分后，未提交者按得分及原序分配 2、1、1、0 路。第四代运行到提交，剪枝路径也做终验。

原始轨迹写入 `upstream/sample/<图名>/trajectory.json`，同图的失败和重试共用 `upstream/costs/` 下的账本。每题完成三种策略后，核对引用和清理回执，释放本题的一次性运行层和制备副本。中断时先核实服务、VM、快照、挂载、映射和打开文件已释放，再归档失败。只在原登记和原账本下继续未执行项。已经派发工具时不得从头重采。

### 离线核验与冻结

在线队列清空且进程退出后执行。两条入口均隔离网络、主目录和模型凭据。缺项时可单独运行 `audit`，输出目录必须是批次下尚不存在的直接子目录。缺项会返回非零并列出全部 24 项。冻结预检失败时生成 `gaps-*/`，不得作为回放清单。

~~~bash
set -eu
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
out="$B/recomputed-$(date +%s%N)"
evaluation/run.sh rollout "$B" audit "$out"
sudo -n cmp "$B/audit/manifest.csv" "$out/manifest.csv"
~~~

[核账](scripts/sampling.py)先验证全部原始轨迹、VM、请求摘要和配置、队列、用量、工具反馈、评分、终验及清理回执。随后[离线构图](../../evaluation/workloads/portable.py)，还原 BPO 和 PaTR 的实际父链，按完整操作及反馈精确折叠 TVCache，复核展开和重折叠。去除模型等待。只有整批通过并独立复算一致才使用 `frozen/` 和 `audit/manifest.csv` 进入[三组回放](REPLAY.md)。

- `probe.csv` 单列探测。`manifest.csv` 列出身份、摘要、用量和资格。推理 token 属于输出，缓存命中属于输入。费用采用核验目录中的最高时段倍率估算。无有效回执的调用单列未知，不按零费用结算。
- `sampled_paths.csv` 记录未冻结片段。异常分别写入 `queue_errors.csv`、`failures.csv` 和 `failed_paths.csv`，区分已派发、已反馈、已提交和已终验。
- `sampling.csv`、`paths.csv`、`prefixes.csv` 分别按图、片段与切点统计。按题检查真实工具、失败后修订、交付物和终验。结合原始记录核对源码构建及修复前后回归，缺证据处保留未知。祖先累计数不可跨片段求和。
