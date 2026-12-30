# 当前测试进度

2026-12-31 · [任务索引](README.md) · [输入与摘要](../workloads/trajectories/README.md) · [下一步选题](NEXT.md) · [历史迁移与调度验收](../archive/test1-e2e.md)

## 当前默认 IDAX 的 C4 BPO 结果

**峰值 8.056 GiB，整图 174.36 秒。相对保留缓存的 TrEnv-X 同栈代理 S，峰值低 19.43%。相对保存时清缓存的 D，峰值低 11.23%。** 两个差值均来自同图跨批比较。最新批只运行了 I，独立部署的原生 TrEnv-X 尚未实测。

| 指标 | 历史 S | 历史 D | 当前 I | I 相对 S | I 相对 D |
| --- | ---: | ---: | ---: | ---: | ---: |
| 整组峰值 GiB | 9.999 | 9.076 | **8.056** | −19.43% | −11.23% |
| 后继并发期均值 GiB | 8.502 | 7.622 | **6.185** | −27.26% | −18.86% |
| 整图内存时间积 GiB·s | 935.39 | 799.48 | **661.98** | −29.23% | −17.20% |
| 两次新增 RAM 导出 MiB | 1614.71 | 901.12 | **615.08** | −61.91% | −31.74% |
| 整图墙钟 s | 183.88 | 178.78 | **174.36** | −5.18% | −2.47% |
| 两次保存合计 s | 2.17 | 1.97 | **2.82** | +0.65 s | +0.85 s |
| 恢复至首次工具反馈均值 s | 10.95 | 9.64 | **9.81** | −1.14 s | +0.17 s |

**数据来源。** [历史 S、D](c4/batches/40N9xYUg/rollout/cost.csv)用 `standard-kvm-clear`（`0ff3a448`）。[当前 I](c4/batches/kVXvC4gp/rollout/cost.csv)取 `round=trial`、`variant=I`，用 `standard-kvm-batched-report`（`946901b4`）。该表的 `r1/I` 是旧版回执。各组均执行 [`4dcd9e11`](../workloads/graphs/rollout/c4/40N9xYUg/frozen/c4-rollout-bpo.json)，每台 1 vCPU、4 GiB，整组 12 GiB、无交换，末波四路，模型等待归零。工程批更新了 guest 内核并重新制备后备。差值按未取整的原表数值计算。旧内核的同版三组结论只适用于[原批](c4/batches/40N9xYUg/rollout/effects.csv)。

**代价与范围。** 本次整图用时缩短，保存仍更慢。默认版同时优化了共享读取和客体空闲页报告，末波峰值还受释放进度影响。单次整组差值无法分解为文件页去重收益，也无法估计稳定加速。见[末波证据](c4/batches/kVXvC4gp/ACCEPTANCE.md#降的是哪部分)与[机制诊断](../../docs/evaluation/README.md#哪些数据能说明共享)。

## 各批次到哪一步

| 批次与范围 | 采样与冻结 | 系统验证 | 结论与未完成项 |
| --- | --- | --- | --- |
| [C4 40N9xYUg](c4/batches/40N9xYUg/ACCEPTANCE.md) | 自然三图通过，BPO / PaTR / TVCache 各 17 / 36 / 23 次 TOOL | [正式计时通过 3/9](c4/batches/40N9xYUg/rollout/status.csv)，均为 BPO。PaTR S 首差，后五组未开始 | [g0p1 第三次工具](c4/batches/40N9xYUg/rollout/divergence.csv)的磁盘可用空间差 4 KiB。按原规则停查，保留分母 |
| [C4 kVXvC4gp](c4/batches/kVXvC4gp/ACCEPTANCE.md) | 复用上批 BPO，图摘要 `4dcd9e11` | 独立 I 组 1/1，17 次工具、5 次交付、5 次终验，27/27 反馈一致 | 已选为默认。未在新内核上同版复测 S、D，未计入原批通过数 |
| [Maven tdBcsxQa](maven/batches/tdBcsxQa/ANALYSIS.md) | 三张自然图及准备阶段受控树。BPO 207 次，单路 34–45 次 | [原三策略两轮](maven/batches/tdBcsxQa/rollout/status.csv)共 18 次整图计时。另有 9 组诊断和 54 组独立后缀 | 原 BPO、PaTR 配受控 TVCache。保留原始首差和补充核验。最新 I 尚未测过 |
| [Maven nZFxdK9O](maven/batches/nZFxdK9O/ACCEPTANCE.md) | 同一实采路径派生八路受控树，85 次工具 | [仅 TVCache](maven/batches/nZFxdK9O/rollout/status.csv)，两轮六次整图计时通过 | 只用于早晚分叉形态研究，不增加实采任务数 |

[早期 C4 自动采样](c4/batches/rqWPq8JD/ACCEPTANCE.md)冻结 0/3、计时 0/9。[单切点工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)仅有 S 双回放。[分片页诊断](c4/batches/ITKvs5XD/ANALYSIS.md)和[优化过程各批](c4/README.md)分别保留。以上均不替代正式对照。

## 下一步要补的证据

- **长序列与跨代共读。** C4 末波有三路读同一版约 301 MiB 分片，但每路只再执行 0–3 次工具。Maven 六个侧枝会各自再执行 17–37 次。按[BPO 筛选依据](NEXT.md#3-用同一张表选题)寻找两种特征同时出现的任务，重点观察[不同父快照的后继重读同版产物](maven/batches/tdBcsxQa/PAGE_CACHE.md#2-bpo-揭示了两种共享机会)，保留弱共读和重写较多的对照。
- **同版系统比较。** 在新批次先验证默认内核上 S、D、I 的开关、生效范围和恢复承诺，再对相同三图计时。现有 `prepare c4` 仍锁定 clear，`idax-prepare c4` 只测独立 I。见[现行方法与证据边界](README.md#怎样判断-idax-的优势)。

## 本次数据与方法复核

按原始成本表核对上方七项指标及相对两组的差值。`evaluation/run.sh corpus verify`、`evaluation/run.sh e2e verify c4`、`evaluation/run.sh e2e verify maven` 通过。历史报告保留当时的测量值，并标出适用版本。此次仅更新说明和数据引用，未新增采样、VM 回放或性能测量。

## 本次输入整理验收

目标是从一次干净检出恢复有效的三图输入，保持原始命令、父链、反馈摘要、失败与准入条件不变。新目录按任务和来源批次组织，归档[原目录验收](../archive/test1-e2e.md)。C4 旧计划原文保存在 `797daa855684`。没有补采、重跑系统或新增性能数据。

| 检查 | 本次结果 |
| --- | --- |
| [采样序列](../workloads/trajectories/index.csv)与[冻结图](../workloads/graphs/rollout/) | `evaluation/run.sh corpus verify` 核对 6 条公开序列、6 张自然图和 2 张受控图。`--raw` 从本机原件重新生成公开序列和自然图，全部一致 |
| 迁移与导出 | `c4`、`maven`、`maven-prefix`、`maven-stages` 四套导出合计 26 个文件，逐字节匹配原批文件。各自通过 `suite.plan`，重复导出到已有目录均被拒绝。仅检出 Git 文件也能核验公开序列、导出原 Maven 实测组合并复核两题的公开表 |
| 结果复算 | `evaluation/run.sh e2e verify c4` 与 `evaluation/run.sh e2e verify maven` 均通过。复核公开表，不改变已有计时缺项 |
| 离线测试 | `evaluation/run.sh test` 6 项，`evaluation/run.sh test rollout` 41 项含冒烟和两项新增输入回归，另核对[目录测试](tests/test_layout.py)。未改系统、任务逻辑和计时路径，未跑全量历史回归 |
| 交付检查 | `evaluation/run.sh check`、仓库布局、文档链接、暂存区及当前提交树检查通过。`check_git_contents.py --all-history` 仍报告 29 个历史生成目录路径。对照基线 `2d0cbfb8` 逐项相同，`evaluation/branching` 14 个、`evaluation/shale` 15 个。本次未改写历史 |
| 清理与保留 | 已移除临时导出。未启动服务、VM、挂载或快照。原批仍被审计与复算引用，保持原位。实验机上的完整轨迹仅本地保留，Git 保存去除输出后的逐操作序列、审计清单和可复原的图 |
