# Codex CLI 开放式采样与离线冻结

[执行约束](../current/ADJUSTMENTS.md) · [八题交付接口](TASKS.md) · [三组回放](REPLAY.md) · [本批验收](results/codex/ACCEPTANCE.md) · [历史 EPCC](results/ACCEPTANCE.md)

本批使用当前宿主用户的 ChatGPT 登录，固定 `codex-cli 0.177.4`、`gpt-6.1-sol`、`high`。从 [登记表](../../evaluation/workloads/rollout_inventory.py)重建顺序、输入与镜像摘要、初始目录、题面与交付契约摘要、提示与输出结构、阶段和预算。每题按 TVCache、BPO、PaTR 顺序采样。八题依次为 Maven、C4、SQLite、DistilBERT、Tokens、Retail、Django、Xarray。旧 EPCC 尝试、费用和冻结图均不进入该批。

**本次首批已停止。** Maven TVCache 出现 CLI 内部重连。旧登记只允许离线复核失败，禁止用下列在线命令重开本次实验或更改原登记。新配置在请求和流重试上限之外，显式关闭 `features.unbounded_connection_retries`，并在收到重连事件时终止 CLI。对应的 [CLI 0.177.4 重连分支](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/responses_retry.rs#L110-L139)在常规流重试上限前处理连接错误。修正后尚未进行真实请求。

## 在线阶段

在仓库根执行。需要当前普通用户的本机文件登录、免交互 sudo、bubblewrap、NUMA 节点 0、CPU 8 至 54 的偶数核、KVM、ublk、已有上游 A 构建和本地只读 registry。保留系统要求的磁盘余量。先核对仓外是否已有同条件的完整批次，已有时直接按下节复算。下列命令仅用于独立新批。

~~~bash
set -eu
umask 077
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
codex --version
codex login status
codex exec --help
B=$(mktemp -d /var/tmp/idax-codex-XXXXXXXX)
setfacl -m u:root:--x "$B"
sudo -n evaluation/run.sh init "$B/upstream"
evaluation/run.sh rollout "$B" register
evaluation/run.sh rollout "$B" probe
evaluation/run.sh rollout "$B" sample
~~~

- 以普通用户运行 `rollout`，入口按需提权。新批目录只给 UID 0 增加穿越权限，便于丢弃部分能力后的 ublk 服务访问。样本、账本和模型原文均留在私有目录。上游制备与采样使用 `prepare … A` 和 `sample`，每 VM 为 2 vCPU、8 GiB。采样器将 AgentENV 与 guest 放入独立网络命名空间，只中继固定镜像仓库，模型工作线程留在宿主网络。
- [客户端](../../evaluation/workloads/codex_provider.py)降到调用者 UID，清空附加组，每次启动独立的文件系统和 PID 命名空间。仅给 CLI 只读绑定原登录文件，无路径指向仓库或其他会话。环境白名单只含临时主目录、路径、语言和必要代理。登录文件不复制、不交给 VM。CLI 版本及捆绑目录摘要不匹配、登录文件身份变化或发现额外工具和指令时停止。保持默认 ChatGPT 服务地址和登录，固定请求和流重试为零，关闭 WebSocket、宿主命令、文件编辑、检索、插件、MCP 和子代理。
- `probe` 单独做一次格式验证，只接受唯一的 `inspect` 加 `pwd`，不执行。已有同批次探测只复核。每次决策用 `codex exec --ephemeral --json --output-schema … --output-last-message … -`，从标准输入传本路和祖先历史、已得分数和当前可见建议。验证退出码、事件顺序、终答文件、输出结构和用量。CLI 未返回的模型型号、底层请求数和美元费用留空。
- [队列和账本](../../evaluation/workloads/codex_ledger.py)对单台宿主的采样进程互斥。同一账号不能另起其他采样。每图至多四个在途 CLI，所有请求和重试共用。进程树退出才释放槽位。每次先持久化预扣 500,000 token，按输入加输出结算，缓存输入为输入子集。未核实用量保留预扣。每图累计上限 20,000,000 token，沿用可核实按量费用 4 美元上限，本入口不启用额外付费。遇可确认的临时错误暂停全队列，遵守服务等待时间或指数退避加抖动。同一决策最多五次。无法核实重试、持续拒绝、鉴权、模型或回执异常时停批。
- [调度](../../evaluation/workloads/rollout.py)保留每条命令的完整原文、退出状态及含持久 shell 状态的反馈摘要。下一步收到最多 2,400 字节反馈。每次工具超时 900 秒。TVCache 两路独立完成后冻结可选建议，后六路逐步选用。七阶段每阶段两次决策。BPO 四阶段上限为 2、4、4、4，主干第 3、7、11 次决策执行检查或准备才保存，实际切点各派生两路。PaTR 四路四代，每代四次决策，全波评分后按得分及原顺序分配 2、1、1、0 路。提交后只做规定的评分或终验，零工具、交付失败、提前结束和未分叉均保留。

采集器只写 `upstream/sample/<图名>/trajectory.json`、真实 VM 证据、`upstream/costs/` 及 `cli/` 私有回执。中断时先核对服务清理、VM、句柄、挂载、映射、打开文件和本批磁盘，再归档失败记录。查清故障后仅在同登记、同登录、同配置、原账本下继续。已完成项不重复，失败路径已派发工具时禁止从头重跑。断点之后没有充分证据时保留缺口。不得通过删除账本或另开批次重抽。

## 离线核账和冻结

确认在线进程退出后执行。以下两条命令均在无外网、无用户主目录及登录文件的隔离环境中运行。核验时不调用 CLI。第二条命令可单独用于未完整批次，输出目录必须是批次下尚未创建的直接子目录。

~~~bash
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
evaluation/run.sh rollout "$B" audit "$B/recomputed"
sudo -n cmp "$B/audit/manifest.csv" "$B/recomputed/manifest.csv"
~~~

[整批核验](scripts/sampling.py)逐项核对登记、原始操作、父链、真实 VM、提示、评分、终验、队列、预扣和清理。缺项或失败时返回非零，保留全量缺口清单。冻结命令在预检拒绝时写入 `gaps-*/manifest.csv`。只有 24 份原始轨迹全部通过才逐项[导出](../../evaluation/workloads/portable.py)。BPO 和 PaTR 还原实际保存和释放，TVCache 用有效动作、命令、标准输入、超时、状态和原反馈摘要折叠，展开复核八路原序，重折叠核对物理图。去除模型等待，保留终验和逻辑重数。独立重算后才写 `audit/manifest.csv`，已有批准批次只复核。

- `probe.csv` 单列探测。`manifest.csv` 列出全部 24 项、输入和两份摘要、用量及资格。未取得冻结图时，合格原始轨迹状态为 `missing_frozen`。`sampled_paths.csv` 保留采样片段。`queue_errors.csv`、`failures.csv` 记录失败和预扣。`failed_paths.csv` 按中断批次的每条路径区分派发、反馈、显式提交和终验，缺少终验时留空。
- `sampling.csv`、`paths.csv`、`prefixes.csv` 分别核对逐图、逐段与各切点数据。祖先累计数不能跨片段加总。按每个额外逻辑副本当时是否可见建议，区分无提示、见过建议和框架固定的合并次数。前缀深度、后继数与增量文件和共读量通过冻结图摘要及节点关联[页级诊断](results/OBSERVATIONS.md)。
- 回放端仅使用通过复核的 24 张冻结图、八份输入、批准清单和对应构建及只读后备。[S、D、I 回放](REPLAY.md)分别执行诊断、换序计时和原后缀独跑。出现首处差异停止相关对照，保留回执，不改命令。用完本批服务并核验释放后，用 `setfacl -x u:root "$B"` 撤销上述临时授权。
