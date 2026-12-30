# 系统优化与实验记录

**运行新实验请从 [evaluation/test1-e2e](../evaluation/test1-e2e/README.md) 开始。** [Maven](../evaluation/test1-e2e/maven/README.md)和[C4](../evaluation/test1-e2e/c4/README.md)按任务隔离，遵循[目录约束](../evaluation/test1-e2e/AGENTS.md)。新 rollout 的[采样与回放规格](../evaluation/workloads/REPLAY.md#模型等待与单机规格)已统一。本目录保存系统优化依据、已确定的计划和历史验收。当前的 [Maven 分析](../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)、[重复文件页归因](../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md)、[公开表](../evaluation/test1-e2e/maven/batches/tdBcsxQa/rollout/)和[下一步](../evaluation/test1-e2e/NEXT.md)在实验目录。

[优化后的测试进度](../evaluation/test1-e2e/ACCEPTANCE.md) · [构建与开关](STATUS.md) · [旧路径和只读计划](REFERENCES.md) · [目录合并验收](rollouts/results/ACCEPTANCE.md#目录合并验收) · [脚本整理验收](../evaluation/archive/test1-e2e.md#脚本整理验收) · [验收模板](ACCEPTANCE_TEMPLATE.md)

**当前 IDAX 默认** [末波内存与配置选择](dax-readahead/results/ACCEPTANCE.md#默认配置与回退)比较[后台合并 0.5 秒](../evaluation/test1-e2e/c4/batches/pHyXVrZU/ACCEPTANCE.md)和[原间隔 2 秒](../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)。选择后者 `946901b4`。本次峰值 8.056 GiB、并发均值 6.185 GiB、耗时 174.36 秒，保持 Linux 自动预读，不启用读后回收。

[Maven 早晚分叉验收](../evaluation/test1-e2e/maven/batches/nZFxdK9O/ACCEPTANCE.md)记录单独重建 TVCache 后的两轮换序对照、各切点 RAM 与重复文件页观测。后续由 [Codex 依据逐工具读写和整条轨迹](current/SAMPLING_DESIGN.md)设计 BPO 保存点、PaTR 父链和 [TVCache 四叶前缀树](../evaluation/workloads/TVCACHE.md)。每图每系统只做一次四路整图回放，取消逐页诊断和独跑后缀。

[C4 三图 40N9xYUg](../evaluation/test1-e2e/c4/batches/40N9xYUg/ACCEPTANCE.md)已冻结三图，BPO 完成 S、D、I 各一次。三个后继使用同版分片。PaTR 因磁盘空间反馈相差 4 KiB 停止，计时通过 3/9。见[逐工具与峰值时序](../evaluation/test1-e2e/c4/batches/40N9xYUg/ANALYSIS.md)。[旧试点 rqWPq8JD](../evaluation/test1-e2e/c4/batches/rqWPq8JD/ACCEPTANCE.md)记录自动流程没有保存的原因与首代超时。

[C4 内存分解 ITKvs5XD](../evaluation/test1-e2e/c4/batches/ITKvs5XD/ANALYSIS.md)对同一 BPO 另作 S、D、I 页诊断。识别 splice 复制时的共享项转换，将同版副本、保存期释放和无探针整组成本分开核对。

[共享读取阶段](shared-reads/PLAN.md)沿用这组问题。在[双分支验收](shared-reads/results/ACCEPTANCE.md)中，复制、预读、大读和稀疏读的普通源缓存插入从每路 2,580 页降到 0。另见[优化后 C4 BPO 一次复测](../evaluation/test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md)。

[DAX 预读阶段](dax-readahead/PLAN.md)把显式预读和自动预读接入同一来源解析路径。[机制验收](dax-readahead/results/ACCEPTANCE.md)核验同版共读、修改隔离和私有扫描。[独立 C4 BPO](../evaluation/test1-e2e/c4/batches/n8FhoSpj/ACCEPTANCE.md)比较原 D、原 I 和前一版。 [读后回收验证](dax-readahead/FOLLOWUP.md)单独检验顺序读完后保留普通页的影响，见[C4 回收版](../evaluation/test1-e2e/c4/batches/p21vxrkR/ACCEPTANCE.md)。

[预读内存分析](dax-readahead/results/ANALYSIS.md)区分了封存源、当次终验新写的文件和两次分散写入之间的干净页。独立样例复现了显式预读提前缓存未改页的情况。

[Linux 自动预读对照](../evaluation/test1-e2e/c4/batches/xYcqxhTg/ACCEPTANCE.md)保留共享读取与显式预读保护，单独恢复原 Linux 自动预读。无读后回收，单轮 C4 BPO 峰值比 D 低 9.16%，耗时高 2.53%。

[共享尾页与减少重复查询](dax-readahead/results/ACCEPTANCE.md#共享尾页与减少重复查询)在原生自动预读版上跳过重复查询，检验不满一页的只读文件、跨页读取和复制。另见[冻结 C4 工程批 gOuhHhid](../evaluation/test1-e2e/c4/batches/gOuhHhid/ACCEPTANCE.md)。

[保存时报告空闲小块](dax-readahead/results/ACCEPTANCE.md#保存时报告空闲小块)检验小于 256 KiB 的空闲块对 RAM 导出的影响。见[C4 工程批 xAnwZB8T](../evaluation/test1-e2e/c4/batches/xAnwZB8T/ACCEPTANCE.md)。

## 四个目录分别看什么

| 目录 | 主要问题 | 先读哪份材料 |
| --- | --- | --- |
| [current](current/) | 如何复用同批轨迹、构建三张四路图并比较真实系统开销 | [采样设计](current/SAMPLING_DESIGN.md) · [系统对照设计](current/ADJUSTMENTS.md) · [C4 和 Maven 工程验证与早期失败](current/results/ACCEPTANCE.md) |
| [standard-kvm](standard-kvm/) | 如何在标准 KVM 上保存、恢复、交接文件页和回收旧 RAM | [已验证组合](standard-kvm/results/CURRENT.md) · [机制取舍](standard-kvm/results/EVIDENCE.md) · [索引交接](standard-kvm/results/indexed-handoff/ACCEPTANCE.md) |
| [agent-rollout](agent-rollout/) | 最早的五张 Agent 图能否在同一协议下重放，成本怎么拆分 | [原计划](agent-rollout/PLAN.md) · [单轮验收](agent-rollout/results/ACCEPTANCE.md) |
| [rollouts](rollouts/README.md) | 历史对照如何选任务、控制冷态、采集分支和验证共享 | [运行成本](rollouts/README.md#运行成本) · [受控采样](rollouts/README.md#受控采样) · [分叉后共享](rollouts/README.md#分叉后共享) · [早期开放式采样](rollouts/README.md#早期开放式采样) |

各批次的构建、策略、图和分母不同，沿用各自的验收表。

## 离线检查

从仓库根按需选择。公共采样和回放见[测试分工](../evaluation/workloads/README.md#测试分工)。历史阶段与归档的[精简验收](../evaluation/archive/test1-e2e.md#离线回归精简验收)记录保留范围。

~~~bash
evaluation/run.sh e2e verify
evaluation/run.sh e2e verify c4
evaluation/run.sh test
evaluation/run.sh check
evaluation/run.sh test history
/usr/bin/python3 -EB idaxfs/scripts/check_layout.py
~~~

完整私有回执复算见 [GPT 批次](rollouts/controlled/gpt/results/EVIDENCE.md)与 [Maven 三图](../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#复算清理与保留决定)。
