# 历史 rollout 实验

[返回优化索引](../README.md) · [当前实验入口](../../evaluation/test1-e2e/README.md) · [历史图集和命令](../../evaluation/archive/README.md)

这里按实验要回答的问题归类。同一主题的回归测试集中维护。每个批次保留自己的原表、失败记录和复算脚本，避免不同输入共用一个分母。

## 运行成本

| 原目录 | 当时要解决的问题 | 验收与数据 |
| --- | --- | --- |
| [readiness](runtime/readiness/) | 六任务双轮换序，核验镜像准备、冷启动、主机平稳度与首读 | [验收](runtime/readiness/results/ACCEPTANCE.md) · [逐图汇总](runtime/readiness/results/summary.csv) |
| [stream](runtime/stream/) | 用 SQLite 与 DistilBERT 区分交接页重读、预读和大读预填的成本 | [验收](runtime/stream/results/ACCEPTANCE.md) · [分阶段对照](runtime/stream/results/comparison.csv) |
| [latency](runtime/latency/) | 检查工具长尾、冷读慢样本、保存恢复时间和扩大预读的取舍 | [验收](runtime/latency/results/ACCEPTANCE.md) · [历史 EPCC 复核](runtime/latency/results/epcc.csv) |

[运行成本测试](runtime/tests/)覆盖三个批次。当前共用的制备与冷态检查在 [evaluation/setup/experiment](../../evaluation/setup/experiment/)。

## 受控采样

| 原目录 | 模型可以决定什么 | 验收与数据 |
| --- | --- | --- |
| [llm](controlled/llm/) | 固定八任务、三种图结构，由 EPCC 选择工具参数 | [验收](controlled/llm/results/ACCEPTANCE.md) · [与六任务受控图比较](controlled/llm/results/comparison.csv) |
| [branching](controlled/branching/) | Flash 在给定工具和探索规则下做多分支决策，离线合并完整前缀 | [验收](controlled/branching/results/ACCEPTANCE.md) · [采样](controlled/branching/results/sampling.csv) · [两批共用的回放器](controlled/branching/scripts/matrix.py) |
| [gpt](controlled/gpt/README.md) | GPT 在同一套探索规则下独立选择方案和参数 | [方法](controlled/gpt/METHOD.md) · [八题读写特征](controlled/gpt/WORKLOADS.md) · [性能](controlled/gpt/PERFORMANCE.md) · [复算](controlled/gpt/results/EVIDENCE.md) |

[受控采样测试](controlled/tests/)核对决策来源、父链和配对。GPT 批次包含 24 张图、两轮 48 对，只比较 IDAX 与同栈基础镜像共享代理。原生 TrEnv-X 和[五系统设计](../../evaluation/docs/README.md)的其他系统不在该分母内。

## 分叉后共享

| 原目录 | 要隔离的机制 | 验收与数据 |
| --- | --- | --- |
| [refill](sharing/refill/) | 两个独立 Maven shell 重读同版父页，验证继承失效后的按需共享 | [验收](sharing/refill/results/ACCEPTANCE.md) · [页级观测](sharing/refill/results/pages.json) · [计时](sharing/refill/results/cost.json) |
| [delivery](sharing/delivery/) | 两个 C4 候选各交给两位消费者，区分准备、候选保存和完整读回 | [验收](sharing/delivery/results/ACCEPTANCE.md) · [分阶段计时](sharing/delivery/results/runs.json) · [页级观测](sharing/delivery/results/pages.json) |

[共享测试](sharing/tests/)覆盖事件流、物理页去重与分段成本。这两项是小规模机制验证。Maven 三策略、受控 TVCache 和 D 清除对照的数据在 [test1-e2e](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)。

## 早期开放式采样

原 `rollouts/results/` 保留[早期 Flash 和单路 Maven 的验收](results/ACCEPTANCE.md)以及[已停止的 Codex CLI 批次](results/codex/ACCEPTANCE.md)。[当前协议与早期失败的对照](../current/results/ACCEPTANCE.md#早期自由采样与当前协议)解释哪些记录可以用来验证回放一致性。

新采集使用 [workloads/SAMPLING.md](../../evaluation/workloads/SAMPLING.md)，离线系统对照使用 [workloads/REPLAY.md](../../evaluation/workloads/REPLAY.md)，逐页读者配对见 [checkpoint/rollout](../../evaluation/checkpoint/rollout/OBSERVATIONS.md)。
