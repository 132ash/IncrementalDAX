# Codex CLI 开放式采样验收

2026-12-29 · Codex · 工作树基线 `57ee5a8f` · [只读执行约束](../../../current/ADJUSTMENTS.md) · [采样与核账](../../CODEX.md) · [回放方法](../../../../evaluation/workloads/REPLAY.md)

**整批未通过。** 24 项已登记，Maven TVCache 中断，23 项未开始，完整原始轨迹 **0/24**。已保留失败回执、用量和复算工具。未构建第一张图，未生成回放批准清单，未运行任何系统对照。本轮无法判断 IDAX 少占多少物理内存。

## 目的与边界

在相同的自主工具轨迹上，对比原版 S、每次 checkpoint 清理 guest 普通文件缓存的 D 和索引交接的 I。分开核算父 RAM 保存量、并发读者的冗余帧和整图成本。八题三策略的真实 VM 轨迹须先全部核验通过，才能在无登录、无网络的环境中构图。冻结摘要和逐项核账全部通过后才能开始系统测试。旧 EPCC、GPT 和 Flash 结果均未用作本批样本。

- 宿主核对 CLI 版本、ChatGPT 登录、非交互参数和模型目录。按用户指定配置 `codex-cli 0.177.4`、`gpt-6.1-sol`、`high`。回执没有返回服务端型号，底层请求次数、订阅额度消耗和美元费用也无法独立核实，保留空值。未启用额外付费。
- [登记](../../../../evaluation/workloads/common/graphs/rollout_inventory.py)固定输入、交付契约、提示、模型和预算。登记摘要为 `ab721daecd53ca3d9af0d34c691bbc9f0410918f5b85117e8c3fa25dbe70d671`。八题的输入摘要、策略和缺口见[完整清单](manifest.csv)。其中 `sample_digest` 和 `digest` 均为空。本表不能用于批准回放。
- 上游 AgentENV A 构建为 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`，NUMA 0，CPU 8 至 54 的偶数核。Maven 使用 8 台独立 VM，每台 2 vCPU、8 GiB、禁外网，命令仅在本路持久 shell 运行。每路七阶段、每阶段两次决策，单个工具限时 900 秒。
- 先用 `rollout … register` 和 `rollout … probe` 完成登记与验证，再执行 `prepare … A maven` 和 `sample … maven rollout-tvcache 8`。本次直接调用单图入口。后续由[批量采集器](../../../../evaluation/workloads/common/sampling/collect.py)按原顺序调用相同入口。探测的唯一结构化决策通过校验，未执行返回命令。

## 真实采样与停批原因

[逐路记录](failed_paths.csv)保留八路全部决策。两条先导路径都显式提交，交付物存在，脚本、INFO、DEBUG、标准错误四项均通过。两路没有形成可展示的连续前缀建议。49 次已验决策中，看到建议和采用建议均为 0。没有离线折叠，无法给出合并次数。

| 路径 | 已验决策 | 派发工具 | 已有反馈 | 非零退出 | 提交轮输入 / 输出 token | 终验 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| t0 | 12 | 11 | 11 | 0 | 11,241 / 218 | 4/4 |
| t1 | 14 | 13 | 13 | 1 | 12,031 / 51 | 4/4 |
| t2 至 t7 | 23 | 23 | 21 | 3 | 未提交 | 未完成 |
| 合计 | 49 | 47 | 45 | 4 | 两次提交 | 2 路通过，6 路未知 |

[失败回执汇总](failures.csv)核对 110 条事件和 49 份反馈。反馈包括 45 次工具、2 次交付物检查和 2 次终验。TVCache 没有过程评分。t6 和 t7 各自的第四次工具动作已派发，未取得反馈，无法确认退出状态或副作用。

**t4 的第四次 CLI 调用出现额外的重连事件。** 它最终以 0 退出且发出完成事件，内部尝试次数仍无法核清。采样器拒绝该决策并停止队列，同行的三次在途请求按取消留账。这四次均未向 VM 发出新命令。外层重试和退避均为 0。断线的网络原因未知。[队列异常表](queue_errors.csv)列明事件、退出码、预扣与 CLI 打印的用量。

| 范围 | CLI 调用 | 已验回执 | 已验输入 / 输出 token | 缓存输入 | 保留预扣 | 预算占用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [独立探测](probe.csv) | 1 | 1 | 403 / 19 | 0 | 0 | 422 |
| Maven TVCache | 53 | 49 | 214,194 / 17,413 | 0 | 2,000,000 | 2,231,607 |

Maven 的在途 CLI 峰值为 4，累计排队 106.280 秒。已验用量 231,607 token，另有 4 次各保留 500,000 token 预扣，合计占用每图 20,000,000 token 上限的 11.16%。这四份被拒或取消的输出另报输入 17,881、输出 1,243 token，仅供核对，未在预扣之上再次累加。预算占用不能代表实际扣费。整个采样过程不计入系统性能。

## 实现、修正与验证范围

1. [宿主客户端](../../../../evaluation/archive/workloads/codex_provider.py)隔离调用者登录、会话、工具和工作目录，交叉校验 JSON 事件、独立终答和用量。[请求账本](../../../../evaluation/archive/workloads/codex_ledger.py)限制并发、串行重试和累计预扣。原登记已将请求和流重试都设为零，但遗漏了独立的连接重试开关。[该版本的 CLI 实现](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/responses_retry.rs#L110-L139)会先检查连接重试分支。现显式关闭 `features.unbounded_connection_retries`，并在读取到重连事件时立即终止子进程。修正后仅使用本地模拟子进程和合成回执验证，未发起真实请求。
2. 原 CLI 配置摘要 `895ee59f007c732d8332f972860f1071867519d18154383a523938802b6721d4` 只允许复算此次失败。修正后的摘要为 `f0a42d5980f58c57b5ea6cdfa64ddec88ea8831c4c485cb80d63c5c5779d850d`。原登记未改写。旧配置无法续采或冻结。
3. [原始记录与调度](../../../../evaluation/workloads/common/sampling/rollout.py)、[离线审计](../../../../evaluation/workloads/common/graphs/sampling.py)和[冻结导出](../../../../evaluation/workloads/common/graphs/portable.py)分离。合成测试覆盖整批检查先于第一张图、末项原始回执损坏、TVCache 精确折叠与展开、BPO 和 PaTR 父链、冻结复算与独立回放输入校验。真实批次只验证了采样和缺口拦截。
4. [页级核算](../../../../evaluation/checkpoint/rollout/OBSERVATIONS.md)按版本、操作进度和同组读者配对，检查观测区间内的帧稳定性。清除后重建子集要求同一次清除对应至少两个确认读者，在 I 侧复核同一批读者并去重。仅做了离线回归。未测 S、D、I 真实开关、保存、恢复、隔离、刷盘与释放，无共享表、成本表或单后缀对照数据。共享收益与时延均未知。

## 离线复算

原始登录文件不在批次目录。原机器可从仓库根运行下列命令。只读私有回执，在独立目录生成五张脱敏表。审计和冻结预检在本批都应返回 1。已逐字节比较两个入口的五份输出，并确认没有 `frozen/` 或 `audit/`。重复复算应另选一个未创建的报告目录。

~~~bash
set -eu
B=/var/tmp/idax-codex-apU1pA5Z
out="$B/recheck-$(date +%s%N)"
rc=0
evaluation/run.sh rollout "$B" audit "$out" || rc=$?
test "$rc" -eq 1
test ! -e "$B/frozen" && test ! -e "$B/audit"
for name in manifest failures failed_paths queue_errors probe; do
    sudo -n cmp "$out/$name.csv" "improvements/rollouts/results/codex/$name.csv"
done
~~~

从仓库根运行 `evaluation/run.sh test` 通过 256 项。下列阶段与相关回归通过 411 项。补充逐路表后单独重跑其中的 `improvements/rollouts`，71 项通过。已核对 `evaluation/run.sh check`、入口语法、文档链接、目录布局、改动空白和只读计划摘要。

~~~bash
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider \
    improvements evaluation/workloads/tests/runner/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
evaluation/run.sh check
bash -n evaluation/run.sh
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
git diff --check
~~~

## 清理与决定

已核验本批 VM、快照句柄、服务、子进程、挂载、映射和打开文件释放。临时只读镜像服务已移除，原镜像服务维持停止状态。保留释放回执后删除本批运行层与制备副本，释放 3,468,046,336 字节，约 3.23 GiB。撤销临时目录穿越授权。仓外保留登记、CLI 回执、预扣账本、失败现场和清理证据。仓库只收录上述汇总，未纳入模型原文或凭据。

交付前再次核对资源并清除本批测试临时目录、重复的 guest 脚本和报表及空闲队列锁。复算五张表均与仓库一致。重新运行统一入口 256 项和阶段相关 411 项测试，全部通过。见[进度与卡点](../../../current/results/ACCEPTANCE.md#旧版采样器工作记录)。

暂存区空白检查的 18 处提示均来自[探针补丁](../../../../evaluation/checkpoint/probes/clear.patch)的上下文行，包含统一差异格式所需的前导空格。该补丁与已安装的清除版构建清单摘要一致，并通过 `git apply --check` 与 `patch --dry-run --fuzz=0`，保留原文。其余文件的空白检查通过。

**保留实现，停止本批。** 六路未完成 VM 已释放，没有可恢复的持久 shell。原约束禁止重跑已执行工具，且配置须整批一致。只有明确获准重采这项并重新登记整批，才可用修正配置重新探测，沿用原失败证据和累计预算。未经授权不重采、不抽换路径，也不以旧图试跑。完整的 24 份真实回执、离线构图与冻结核验均通过后，才能进入三组对照。
