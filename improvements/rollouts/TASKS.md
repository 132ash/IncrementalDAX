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

[执行约束](../current/ADJUSTMENTS.md) · [历史批次清理记录](results/ACCEPTANCE.md) · [回放与复算](REPLAY.md)

**以下入口仅说明旧 EPCC 实现。该批次已清理，不执行下列命令续采。新批次见[执行约束](../current/ADJUSTMENTS.md)。**

[登记表生成器](../../evaluation/workloads/rollout_inventory.py)固定八题、三种策略、镜像和输入摘要、工作目录、交付契约摘要及预算。Maven 排第一，每题依次执行 TVCache、BPO、PaTR。每次决策使用相同的 EPCC `gpt-6.1-sol`，只调用 Responses，最多输出 4,096 token。每图含所有失败和重试累计不超过 4 美元和 2,000 万 token。单次 shell 上限 900 秒，记录持久 shell 状态和反馈摘要。历史中保留本路与祖先的每次命令、至多 2,400 字节的反馈和已有过程分。AgentENV A 每台为 2 vCPU、8 GiB，模型请求走宿主，VM 不可访问外网。

| [策略](../../evaluation/workloads/rollout.py) | 决策上限与切点 |
| --- | --- |
| TVCache | 每路七个阶段，每阶段最多两次决策。先独立完成两路，再冻结其实际执行的连续检查或准备前缀。最多保留前六步可识别的短命令，按重复路数优先，同分沿用先导顺序。后六路仅在操作和反馈前缀完全匹配时看到下一条建议，采纳也要在本路重新执行。旧 GPT、Flash 的固定步骤和两张会话图的手工准备只留来源、重复和分歧记录。 |
| BPO | 四阶段依次为 2、4、4、4 次决策。全程第 3、7、11 次决策为当阶段首步，执行检查或准备后保存。若直接试解或已提交则缺少该切点，不向后挪。主干完成后从每个实际切点各派生两路，沿用剩余预算。 |
| PaTR | 初始四路，最多四代，每代上限四次决策。全波评分完成后，未提交者依分数和原顺序分配 2、1、1、0 路，提前结束可能减小后续宽度。终验、保存和退出有独立屏障。 |

### 可重复的操作

旧 [登记器](../../evaluation/workloads/rollout_inventory.py)对新批写 `registration.json`。此前的 `registration-resume.json` 仅用于将单路登记改为四路，已随旧批次清理。下面保留原入口用法，便于查阅历史结果。

~~~bash
umask 077
B=$(mktemp -d /var/tmp/idax-rollouts-XXXXXXXX)
sudo -n evaluation/run.sh init "$B/upstream"
~~~

宿主上的 ublk 进程会丢弃绕过目录权限的能力。若 `B` 或 `B/upstream` 由普通用户持有且为 0700，运行前只向 UID 0 临时授予穿越权限，结束后撤销本次添加的 ACL。也可直接使用 root 持有的私有目录。

~~~bash
for dir in "$B" "$B/upstream"; do
    if [[ -O "$dir" && $(stat -c %a "$dir") == 700 && $(id -u) != 0 ]]; then
        setfacl -m u:root:--x "$dir"
    fi
done
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.scripts.sampling "$B" --register
~~~

**跳过 RPM、TPM 核验。** 采样、续采、核账和冻结均无需 `$B/epcc-limits.json`。未知的速率和来源摘要留空，不能用并发数或假定的速率填充。确保同凭据未从其他主机或客户端发起请求。按[环境说明](../../evaluation/setup/README.md)启用本地只读镜像服务。

~~~bash
sudo -n --preserve-env=EPCC_API_KEY /usr/bin/python3 -EBu \
  -m improvements.rollouts.scripts.collect "$B" sample
~~~

[采集器](scripts/collect.py)先检查旧账本和批次登记，再分别调用 `evaluation/run.sh prepare … A` 和 `sample`。制备子进程不接收密钥。已成功的图仅复核。失败时先核实服务清理，保留 `upstream/failed/图名-序号` 和原预扣，并停止整批。没有清理证明的现场保留原位。先核实失败原因、VM 和快照释放，再显式续采。不要通过另起账本消除旧失败。

[请求队列](../../evaluation/workloads/request_queue.py)以宿主文件锁排除第二个采样进程。[入口](../../evaluation/workloads/agent.py)的宿主工作线程数、[客户端](../../evaluation/workloads/agent_provider.py)的连接数和请求槽位均为 4。全部分支与重试共用这些槽位。每次首发和重试均按输入保守估计与最大输出预扣。遇到 429、临时 5xx 或连接超时，全队列暂停新请求，遵守 `Retry-After`，未指定时指数退避并加入抖动。多个暂停取最晚截止时间。同一决策串行尝试，含首发最多五次。认证、参数、配额、计价、模型、回执结构或用量异常立即停止。客户端不执行未经校验的命令，不切换模型。取消时等在途工作线程退出，未确认用量继续占用预算。

全部 24 份采样完成、采样进程结束、资源清理后，另起无凭据进程。该阶段不制备、不采样、不运行系统对照。对本次新加的穿越权限，服务使用完相应目录后用 `setfacl -x u:root "$dir"` 撤销，保留既有 ACL。若还要在同一批次回放，保留批次根目录的穿越权限至回放服务退出。

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY
sudo -n /usr/bin/python3 -EBu -m improvements.rollouts.scripts.collect "$B" freeze
~~~

先对 24 份原始记录核验完整性和预算，才逐图调用 `evaluation/run.sh freeze`。再次由原始记录重建可移植输入，检查逐路展开、重折叠、操作、提示、输入和图摘要、VM 生命周期及费用。已有冻结图须一致。只有 `audit/manifest.csv` 的 24 项都通过，才进入[无模型回放](REPLAY.md)。

### 只复算采样回执

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY
sudo -n /usr/bin/python3 -EB -m improvements.rollouts.scripts.sampling \
  "$B" "$B/recomputed-sampling" --quarantine-overflow
~~~

目标目录必须尚不存在。默认拒绝超出当次输出预算的回执。上例允许列出历史超限明细，超限尝试始终不能提供合格图。缺项或失败时仍写全量清单（[历史示例](results/manifest.csv)），进程返回非零。未获得的摘要、排队时间和用量不能填为零。

- [逐图账本](scripts/billing.py)按每次请求的计价和预算约定检查费率、预扣、结算、请求序号、同一决策重试和在途峰值。配置上限为 4，实测峰值可低于 4。早期 JSON 尝试的上限是 1,536，新版 `shell-v1` 为 4,096。未知用量保留全额预扣。`usage_usd` 与 `held_usd` 之和为 `estimated_usd`。实际收费以服务账单为准。
- [核账输出](scripts/sampling.py)中 `failures.csv` 按失败尝试记录有反馈的命令、终验和异常。超限明细另列于 `overflow.csv`，相关尝试列于 `rejected.csv`。图级费用已包含这些尝试。`max_inflight` 在清单里指最后一次尝试，旧账本只能复原同时未结算的预扣数。新协议逐条核对客户端记录的 `inflight`、`http_peak`、起止时间和暂停，允许请求乱序完成。`queued_ns` 是请求排队时间之和，含退避。`backoff_ns` 按全队列可重试暂停区间的并集计算，不能再加到排队时间上。
- 缺少冻结输入时，核验通过的原始轨迹标记为 `missing_frozen`。`sampled_paths.csv`只列真实 VM 片段，按 `decisions` 与 `tools` 加总，祖先链累计列不能重复加。`roles` 列出片段内的决策序列，`submit_output_tokens` 只列提交那次响应的全部输出用量，其他片段留空。`queue_errors.csv`只含启用四路队列后未取得合格回执的请求，按图、尝试序号及预扣序号定位。`canonical_bytes` 为预扣时规范化请求体字节数，`elapsed_ns` 量到客户端记账边界，取消时可能含等待在途线程退出的时间。
- 有合格图时，`sampling.csv` 报决策、实际操作、失败、终验、无分叉和退化情况。`paths.csv` 列出各采样 VM 和祖先链决策数，区分显式采纳、手动输入相同命令与改写。`prefixes.csv` 按实际 VM 片段记操作深度、后继数和逻辑重数。每条折叠边按逻辑路序取首份实际执行，额外各份按自身可见的建议归入 `merged_visible` 或 `merged_unhinted`，框架固定操作归入 `merged_fixed`。没有建议的先导也在分母内。增量文件及页复用按同一图摘要和节点连接[独立诊断](results/OBSERVATIONS.md)。
