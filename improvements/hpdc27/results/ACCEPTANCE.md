# HPDC ’27 论文主线与文档验收

2026-12-23 · 工作区基线 `59ddc6f7` 及已有的[五图单轮结果](../../agent-rollout/results/ACCEPTANCE.md)

**文档验收通过。** [项目入口](../../../README.md)和[论文主线](../../../docs/design/08-paper-narrative.md)围绕固定资源下多代并行 Agent 分支的执行成本展开。本次只调整研究问题、证据组织与导航，未改变构建、开关、工作负载或[初测计划](../../agent-rollout/PLAN.md)。

## 目的与判断

读者应能从封层后数据不可变这一事实推导出文件页共享的机会，解释三个挑战和对应机制，并区分设计能力、当前配置和实测效果。

- [核心洞见](../../../docs/design/08-paper-narrative.md#核心洞见)解释 OverlayBD 封存私有层后仍可能重复填页的原因。[三个挑战](../../../docs/design/08-paper-narrative.md#三个挑战)分别对应按块版本重建共享、页粒度写隔离与检查点交接、保留共享的历史层回收。[AgentENV 与 IDAX 的实现差异](../../../docs/implementation/01-codebase-guide.md#与原生-agentenv-的差异)按这三个问题归类。
- [Evaluation](../../../docs/evaluation/README.md)分别引用标准 KVM 的单轮整图结果、历史机制对照和未饱和的扩展性试验。同期工作 Shale 不纳入论文对照，已有机制记录保留。[延迟块绑定](../../../docs/design/09-late-block-binding.md)独立于当前贡献。

## 验证与边界

没有新增性能测量。按[公开表复算说明](../../agent-rollout/results/REPRODUCE.md)运行 `/usr/bin/python3 -B -m improvements.agent-rollout.scripts.summary`。核对五图每组各一次、零模型等待、同机恢复和每组 589 份反馈。IDAX 相对 AgentENV 合计墙钟低 17.03%，计入三次镜像制备后低 9.45%，回放内存积分低 50.49%。两张 Ruff 图贡献积分差的 98.60%。

按图、波、分支核对[逐次恢复](../../agent-rollout/results/tables/restores.csv)，Ruff BPO 第六波八次中六次更慢，[整波](../../agent-rollout/results/tables/waves.csv)仍从 133.23 降至 96.51 秒。Ruff PATR 第 2 至 5 波七次[保存](../../agent-rollout/results/tables/saves.csv)的新增 RAM 层合计从 17.97 降至 2.88 GiB。以上差值不能单独归因于 DAX。单机容量和持续吞吐要等同一负载下有并发度、反馈时限和失败记录配套的测量后再判断。

## 五图机制复核

只读复用单轮初测的私有回执。按[回执表](../../agent-rollout/results/tables/receipts.csv)筛选 C，以图名定位对应任务批次的 `replay/<图名>/C/result.json`，先逐份比对 `result_sha256`。五份一致。检查 `evidence.services.server.env`，五份均显式开启增量封层、增量 DAX、主动交接与 RAM 零值处理，压实为 `auto` 且 `selective=on`。Native GC、绑定退役和清退未覆盖[源码默认值](../../STATUS.md#存储启动和生命周期)。

只取 `events` 中的 `SNAPSHOT`，避免恢复时重复计算。按图和 `branch_id` 对齐[公开交接表](../../agent-rollout/results/tables/capture.csv)的 `branch`，核对[捕获字段](../../../evaluation/workloads/runner/vm/dax_evidence.py#L112-L142)。各次 `dax.capture` 的 `incremental_seal` 与 `handoff_enabled` 均为真，`payload_copy_bytes` 均为零。普通封层没有复制正文，冻结写回另计。

| 图 | 保存次数 | 安装页数大于零 | 其中增量安装页数大于零 | 发生压实 |
| --- | ---: | ---: | ---: | ---: |
| Xarray BPO | 2 | 2 | 2 | 0 |
| Django PATR | 7 | 7 | 7 | 0 |
| Django TVCache | 2 | 2 | 2 | 0 |
| Ruff BPO | 4 | 4 | 3 | 0 |
| Ruff PATR 长图 | 8 | 8 | 8 | 0 |
| 合计 | 23 | 23 | 22 | 0 |

后三列按保存次数统计，分别判断 `installed_pages > 0`、`incremental_installed_pages > 0` 和 `compaction` 非空。Ruff BPO 的 `trunk4` 仅安装基底页。安装量不能折算为后继实际共享的物理页数。五图未量出 Native GC 净释放量，压实的作用由[历史 F2 与 F3](../../../docs/design/07-evaluation-results.md#L141-L160)说明。若要归因当前构建的回收收益，需有实际触发并区分存活引用、迁移字节和净释放量的同条件对照。

## 交付与清理

本阶段初次整理时，`evaluation/run.sh test` 通过 17 项，`evaluation/run.sh check` 核对五图和四条片段，`/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/agent-rollout/tests` 通过 6 项。本轮仅重组文档并复核回执，入口和代码未变，沿用上述测试。已复查本次文档的本地链接、锚点、变更清单和空白字符，核对执行计划与已有五图结果的 SHA-256 未变。

复用工作区已有的表和脚本，未启动 VM 或模型服务，没有新增挂载、映射、快照或实验批次。保留已有未提交文件，无本次临时导出需要清理。
