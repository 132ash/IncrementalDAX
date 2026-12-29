# 开放式 rollout 阶段验收

## EPCC Flash 采样器验收

2026-12-29 · 基线 `4ebf9e49` · [执行约束](../../current/ADJUSTMENTS.md#epcc-采样与离线构图) · [运行指南](../TASKS.md#采样入口与范围) · [进度与卡点](../../current/PROGRESS.md)

**采样器接入和最小探测通过。正式轨迹 0/24，整批尚未冻结。** 本次验证开放式八题三策略能否通过 EPCC 请求 `deepseek-v4-flash`、开启思考并指定 `high`，让模型根据真实反馈持续求解。旧受控图、历史计价和 Codex 失败记录保留原口径。

- [请求与解析](../../../evaluation/workloads/flash.py)只接受完整、唯一、可核验的 JSON 动作，记录请求配置摘要、实际返回型号、思考证据与用量。思考正文不进轨迹。截断、降级、额外工具调用或含糊回执会阻止命令执行。
- [调度](../../../evaluation/workloads/rollout.py)取消客户端 token 上限、阶段步数和整图费用限制。BPO 以试解后的检查或准备为切点，PaTR 以试解或提交为评分边界，TVCache 按八路实际提交折叠。保留四个在途请求、单次请求故障退避、单命令超时、剪枝和独立终验。
- [核账](../scripts/billing.py)区分已核实用量和未知请求。导出前检查全部原始轨迹，冻结后从私有回执重新构图并比较摘要。当前回放入口拒绝旧来源。

| 真实探测 | 结果 |
| --- | --- |
| 独立请求 | 1 次，峰值 1，重试 0，返回 `deepseek-flash`。唯一动作符合 `inspect` 加 `pwd` 的要求，未执行 |
| 推理证据 | 请求 `thinking.type=enabled`、`reasoning_effort=high`。回执有思考证据，未回显档位。输入 400，输出 62，输出中含推理 50，缓存命中 0，合计 462 token |
| 费用 | 按已核实目录中的最高时段倍率估计 0.0001944 美元。实扣未知。未计入任一正式任务 |
| 隔离复算 | 探测状态 `verified`，24 项全部 `missing`。审计与冻结预检均返回 1，两份缺口报表逐字节一致，未生成回放清单 |

首次复算时，新账本适配器收到多余的目录参数，探测被误判为无效。已修复参数传递，用同一份原始回执复核通过。再次运行登记和探测入口后文件摘要不变，未重复请求模型。

仓外目录为 `/var/tmp/idax-flash-x5U5Q6yE`。登记规范化摘要为 `b5877d9fdf3454cad8936c27709e4d60a477ca2cb002b0e261d4c88dba42cede`，探测账本文件摘要为 `e65ae25360896c27d0502d33feb8809ad6f876de7a5bdf89d2cfc3e110d932dc`。在同一台宿主离线复核本次状态可运行以下命令。

~~~bash
set -eu
B=/var/tmp/idax-flash-x5U5Q6yE
out="$B/recheck-$(date +%s%N)"
rc=0
evaluation/run.sh rollout "$B" audit "$out" || rc=$?
test "$rc" -eq 1
for name in manifest probe; do
    sudo -n cmp "$out/$name.csv" "$B/verified-report/$name.csv"
done
~~~

`evaluation/run.sh test` 通过 269 项。使用以下命令运行阶段和相关回归，通过 415 项。`evaluation/run.sh check`、入口脚本语法、布局与链接检查通过。除授权修改的当前计划外，其余 19 份计划摘要不变。[Codex 失败批次](codex/ACCEPTANCE.md)的五张表从仓外原件逐字节复现。

~~~bash
unset EPCC_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY CODEX_API_KEY
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider \
    improvements evaluation/workloads/tests/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
~~~

[模拟传输测试](../../../evaluation/workloads/tests/test_flash.py)覆盖每路 24 次工具操作、超出原模型用量和费用门槛后继续提交、长路径回放、截断与歧义拒绝。[整批测试](../tests/test_cli_batch.py)使用模拟 VM 结果，核对最后一项缺失、配置篡改、完整冻结、独立复算、脱离私有目录核验和未完成命令。合成结果只验证程序行为。

本次未启动 VM、快照、正式采样、诊断或计时。已核实本批进程退出，未发现遗留挂载、映射或打开文件。清除回归临时目录、重复报表和空闲队列锁，保留登记、探测及一份可复核的缺口报表。保留新采样器，待真实采齐后核查任务交付、失败后修订和可复现性。整批复核通过之前无法报告共享收益或性能变化。

## 历史 EPCC GPT 批次清理

2026-12-29 · Codex · 工作树基线 `57ee5a8f` · [只读执行约束](../../current/ADJUSTMENTS.md) · [采样与冻结](../TASKS.md) · [三组回放](../REPLAY.md)

**2026-12-29，EPCC 开放式采样已终止并清理。** Django TVCache 两次收到 HTTP 400，整批未冻结，未运行系统对照。按用户要求删除此次续采产生的 18 份原图、4 次失败现场、续采登记、账本增量、导出和临时日志。此次续采共发起 497 次请求，含未核实预扣的预算占用为 0.366916721 美元。清理不撤销已发生的用量，不再从该批次续采或复算。

已核对服务清理回执、进程、挂载、映射、打开文件及后备引用，清除失效的队列状态，仓外释放约 112.7 MiB。保留续采前的登记和历史记录，两个账本已与早期原件逐字节核对。[清单](manifest.csv)、[失败表](failures.csv)与[超限表](overflow.csv)对应 12 月 28 日的历史快照。旧 GPT 和 Flash 冻结图未变。本节数据不计入新的 Flash 采样批次。

## 历史 EPCC 可用性验证

**2026-12-29，EPCC `gpt-6.1-sol` 单次真实推理通过。** 宿主独占请求队列，核对计价目录和默认组后，向 Responses 接口发送一次独立请求。要求模型按 `shell-v1` 格式给出显示当前工作目录的无参数内建命令。[项目解析器](../../../evaluation/workloads/agent_provider.py)核对了返回型号、请求标识、完成状态、唯一终答和用量。决策为 `inspect`，命令为 `pwd`，与预期一致。未执行命令，未重试或切换模型。

| HTTP | 状态 | 请求耗时 | 输入 token | 输出 token | 估费（美元） |
| ---: | --- | ---: | ---: | ---: | ---: |
| 200 | `completed` | 6.473 秒 | 54 | 7 | 0.000012015 |

独立回执保存在仓外 `/var/tmp/idax-epcc-check-7sip_o_k/service.jsonl`。已核对预扣、结算与合计 61 token，探测费用单列。请求进程已退出，宿主锁已释放。未启动 VM，未增加采样轨迹。此回执只验证当时的 EPCC 服务和格式，不适用于新批次。

## 2026-12-28 采样状态

**部分通过。已完成当时的实现、离线验证和 24 项登记，真实实验未通过当时的采样门槛。** EPCC 的账户模型列表包含 `gpt-6.1-sol`，公开计价目录与本地费率及默认计费组一致。模型列表、价格、服务状态、公告、账户用量和相关响应头均未给出该凭据适用的每分钟请求数与 token 数。单模型详情查询返回 HTTP 200 但正文为错误，未据此判断可用性。当天因无法核实 RPM 和 TPM 停止。当天没有发出新推理请求，没有切换模型。

当日仓外 `preflight/manifest.csv` 的 24 项中 **0 张合格，2 张有历史失败尝试，22 张缺失**。当天未启动采样 VM，未冻结任何新图，未进行页级诊断、无探针计时或单路后缀实验。没有性能数据，不能判断相对任一基线的共享增益、清除成本或时延。未观测的量留空。

## 要验证的问题

在同一真实探索图上，IDAX 相对原版 S 和每次保存清除 guest 可回收普通文件页的 D，能减少多少份并发驻留的同版本副本。交付标准为八题各三策略全部完成采样与核账，再用同一份冻结输入分别诊断和计时。交付失败、退化或无分叉的完整轨迹都在分母内。按同进度、同版页和相同读者集合配对，单列确认清除后重建的部分。父 RAM 新增量与后继物理冗余分开计算。

## 已交付和适用范围

- [八题接口](../TASKS.md)与[调度器](../../../evaluation/workloads/rollout.py)使用固定交付检查、独立持久 shell 和真实父链。BPO 固定在第 3、7、11 次决策的检查或准备后保存，直接试解则缺少该切点。TVCache 前两路无提示，后六路只接收匹配的可选准备前缀。PaTR 按本代得分与原序分配后继。采样和回放均在全波评分完成后执行终验。
- [采集入口](../scripts/collect.py)将采样和冻结拆为不同进程。[请求队列](../../../evaluation/workloads/request_queue.py)在宿主上互斥采图。[客户端](../../../evaluation/workloads/agent_provider.py)与[入口](../../../evaluation/workloads/agent.py)统一使用 4 个工作线程、连接和请求槽，首发与重试共用。全队列遵守退避及 `Retry-After`，异常停发并等待在途线程退出。核账重建乱序完成、重试、暂停并集和并发峰值。RPM、TPM 及来源摘要留空。宿主锁无法限制其他主机或无关客户端。
- [核账](../scripts/sampling.py)与[整批检查](../../../evaluation/workloads/rollout_inventory.py)约束原始轨迹、决策、费用、冻结图和真实 VM 证据。[原图核验](../../llm/scripts/provenance.py)独立于可移植输入生成。冻结前须收齐 24 图。回放时只需批准清单、冻结输入与匹配的构建和后备。旧图不能选择实验清除构建。保留原有历史图、校验和默认安装。
- [整批回放](../scripts/suite.py)独立执行三组诊断、两轮反序计时及原后缀独跑。S 和 D 使用同一代理，D 显式传 `--clear-cache`，I 为 `C --handoff indexed`。按[成本表](../scripts/cost.py)和[共享表](OBSERVATIONS.md)分别复算。未捕获足够同进度样本时共享量未知，不能当作零。从实际分叉点选直接后继均为终局的最后一处，逐路重建父链，独跑时跨分支共享为零。未新增消融组。

## 输入和历史失败核账

仓外历史目录为 `/var/tmp/idax-rollouts-SZKPi9NS`。登记内容的规范化摘要为 `e8b5a592aba65e880ab64bdcc37f4062e8fc0b8a1a4ba5606bdbf0e00bb9b247`。从此前的 `/var/tmp/idax-rollouts-RHoDlhD4` 仅继承同图四份已清理的失败记录及两个累计账本，逐文件比对一致。此次登记不能补证旧尝试当时的并发和限额。原目录另有旧 Maven 图的单组回执，未纳入本批，未重跑。

| 图 | 历史尝试 | 预扣请求 | 有用量回执 | 未核实 | 计入预算的 token | 累计估费（美元） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Maven TVCache | 3 | 137 | 76 | 61 | 1,136,740 | 0.292514608 |
| C4 PaTR | 1 | 27 | 5 | 22 | 162,553 | 0.047291861 |
| 合计 | 4 | 164 | 81 | 83 | 1,299,293 | 0.339806469 |

- [按次明细](failures.csv)中，四次历史尝试有实际反馈的 TOOL 共 76 次，5 次退出非零。6 次终验中 2 次通过，均未形成完整图。旧账本未结算预扣峰值依次为 Maven 4、4、2 和 C4 4。它们不能证明本批的四路上限已在线生效。
- 83 笔用量未核实，其中 71 笔 HTTP 200 没有合格决策，含 5 笔明确记录消息数量异常，另有 1 笔 HTTP 400、2 笔读取超时和 9 笔未结算。没有 HTTP 429 记录。旧回执不足以确定 400 的请求格式或长度原因，也不能证明消息异常源于并发。新客户端拒绝含糊的多条候选，只有明确标记的说明和唯一终答可以分开解析。
- [C4 三条超限记录](overflow.csv)包含在历史 81 笔有用量回执中。原上限 1,536，回执分别为 1,952、2,048、1,926。后续声明的 4,096 不追溯适用。核实用量按费率估算 0.036988969 美元，未知量保留预扣 0.302817500 美元。上表是预算占用，未核对服务方最终账单。当时每图按累计 4 美元和 2,000 万 token 约束。

## 验证记录

上游 A 构建为 `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b`。S、D、I 解析到同一 [standard-kvm-clear 安装](../../../evaluation/setup/README.md#每次保存清除-guest-普通文件缓存)，构建为 `0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548`。静态复核 12 件制品、869 项优化输入及配套 `file_rq.ko`，未重建。每台 1 vCPU、4 GiB，每组 12 GiB、无交换、20 个连续一秒平稳区间、零等待、相同只读后备是回放检查条件，本轮没有真实开关读回、隔离、FLUSH 或页框证据。

以下为清理前的 EPCC 实现验证记录。统一入口通过 211 项，阶段及相关回归通过 400 项。通过模拟传输验证全队列退避、跨进程互斥、请求乱序、取消和错误分类，模拟决策覆盖八题三策略及独跑投影，验证缺图、错误回执、首处反馈差异和不同读者集合的处理。模拟结果只用于测试代码。检查器最初因宿主 Bash 启动文件干扰失败，改用 `--norc`。新增清除构建检查还暴露旧 Xarray 无目标预检的兼容问题，修正后重新通过。

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -EB -m pytest -q --import-mode=importlib -p no:cacheprovider \
  improvements evaluation/workloads/tests/test_standard_target.py evaluation/checkpoint/tests/test_writers.py
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
bash -n evaluation/run.sh
git diff --check
~~~
