# test1-e2e · 真实工具轨迹上的系统对照

[当前测试进度](ACCEPTANCE.md) · [下一步选题与测试](NEXT.md) · [实采轨迹和冻结图](../workloads/trajectories/README.md) · [目录约束](AGENTS.md)

这里记录同一张分叉图在 S、D、I 上的系统成本。S 是保留普通缓存和父 RAM 写时复制的 TrEnv-X 同栈代理，D 在保存时清理普通缓存，I 用按写入索引交接和增量映射。比较整组内存、RAM 导出和时延。页级诊断与系统计时分批解释。

## 按任务查结果

| 任务 | 采样、构图与成本 | 专项验证 |
| --- | --- | --- |
| [C4 任务索引](c4/README.md) | [40N9xYUg 实采三图与首差](c4/batches/40N9xYUg/ANALYSIS.md) · [逐工具表](c4/batches/40N9xYUg/rollout/tools.csv) | [分片物理共享](c4/batches/ITKvs5XD/ANALYSIS.md) · [最新默认版单组 BPO](c4/batches/kVXvC4gp/ACCEPTANCE.md) · [早期试点缺项](c4/batches/rqWPq8JD/ACCEPTANCE.md) |
| [Maven 任务索引](maven/README.md) | [tdBcsxQa 历史三策略](maven/batches/tdBcsxQa/ANALYSIS.md) · [文件页归因](maven/batches/tdBcsxQa/PAGE_CACHE.md) | [nZFxdK9O 早晚分叉](maven/batches/nZFxdK9O/ACCEPTANCE.md) · [交互树](maven/batches/nZFxdK9O/rollout/tree.html) |

任务目录维护本题的 `scripts/`、`tests/` 和 `batches/<批次>/`。精简表在批次的 `rollout/`，分析、失败分母和验收与表同批。跨任务的目录测试留在 [tests/](tests/)。历史目录调整与调度改动见[归档验收](../archive/test1-e2e.md)。

## 按工作阶段查入口

| 阶段 | 入口 |
| --- | --- |
| 复查与选题 | `evaluation/run.sh corpus verify` 核对仓内输入。`evaluation/run.sh e2e verify c4` 和 `evaluation/run.sh e2e verify maven` 复核结果表，保留未执行项 |
| 采样与构图 | 先执行 [BPO 筛选](NEXT.md)。对入选任务按[采样规则](../workloads/SAMPLING.md)和[分叉规则](../workloads/TVCACHE.md)完成三图，先离线核验再冻结 |
| 导出与制备 | 从[已核验输入](../workloads/trajectories/README.md#离线核验和导出)导出至仓库外新批次。按[构建指引](../setup/README.md)选择与原登记相符的范围，核对后备、资源和恢复承诺 |
| 系统对照 | [当前协议](../workloads/REPLAY.md#正式系统对照)每图按四路调度，S、D、I 各冷启动一次，零模型等待，不跑页级诊断和独立后缀。每题三图共九次。Maven 旧批按[原调度](../workloads/REPLAY.md#历史批次的对照与复算)核对 |
| 复算与交付 | [回放表](../workloads/REPLAY.md#输出与复算)按原始回执复算。先保留首差、失败、回退和清理证据，再更新批次验收与[测试进度](ACCEPTANCE.md) |
