# test1-e2e · 真实工具轨迹上的内存对照

[下一步](NEXT.md) · [采样与冻结](../workloads/SAMPLING.md) · [TVCache 分叉规则](../workloads/TVCACHE.md) · [系统回放](../workloads/REPLAY.md) · [目录约束](AGENTS.md) · [目录验收](ACCEPTANCE.md)

**每题三张冻结图，共 9 次整图计时。** 后续按 BPO → PaTR → TVCache 共用同批轨迹。由 [Codex 先分析完整轨迹与逐工具读写，再设计三张图](../../improvements/current/SAMPLING_DESIGN.md)。自动识别结果只供参考。每波最多四台 VM，采样和回放均为每台 1 vCPU、4 GiB，回放[移除模型等待](../workloads/REPLAY.md#模型等待与单机规格)。

每张图依次冷启 S、D、I 各一次。S 是保留普通缓存与父 RAM 写时复制的 TrEnv-X 同栈代理。D 在 S 上增加保存前清缓存。I 使用 IDAX 的索引交接和增量映射。比较整组内存、RAM 导出和时延。新批省去页诊断与独跑后缀，单轮数据无法验证稳定收益或计算消除重复文件页对峰值的贡献。

[四路调度验收](ACCEPTANCE.md#四路共用轨迹与单轮整图验收)覆盖原 `shared-rollout-v1` 的自动调度。新要求见[三图构图文档验收](ACCEPTANCE.md#三图构图文档验收)。C4 通过 [`--codex-design`](../workloads/SAMPLING.md#c4-逐次决定与续采) 接收切点、代际比较和四路来源，按记录核验。

## 已有批次

| 任务 | 已有证据 | 可以回答的问题 |
| --- | --- | --- |
| [C4 三图](c4/README.md) | [40N9xYUg 分析](c4/batches/40N9xYUg/ANALYSIS.md)与[部分通过验收](c4/batches/40N9xYUg/ACCEPTANCE.md)，冻结 3/3，计时通过 3/9 | 同版分片如何跨两次保存，BPO 三组峰值在何时出现，PaTR 为何在首次保存前停止 |
| [C4 分片物理页](c4/batches/ITKvs5XD/ANALYSIS.md) | [ITKvs5XD 独立工程验收](c4/batches/ITKvs5XD/ACCEPTANCE.md)，仅复用 40N9xYUg 冻结 BPO | 为什么 D 和 I 在复制分片时都留有约 600 MiB 冗余，哪些文件真正共享了物理页 |
| [C4 优化后 BPO](c4/batches/SDVhpHJd/ACCEPTANCE.md) | [SDVhpHJd](c4/batches/SDVhpHJd/rollout/) 单独运行一次共享读取版 I，复核原 D 和旧 I | 共享读取对峰值、内存时间积和工具时延的影响 |
| [C4 DAX 预读](c4/batches/n8FhoSpj/ACCEPTANCE.md) | [n8FhoSpj](c4/batches/n8FhoSpj/rollout/) 独立回放同一冻结 BPO 一次，对照原 D、原 I 和上一版 I | 恢复批量读取后的峰值、墙钟和读请求 |
| [C4 顺序读回收](c4/batches/p21vxrkR/ACCEPTANCE.md) | [p21vxrkR](c4/batches/p21vxrkR/rollout/) 同一冻结 BPO 的回收版单次对照 | 大文件普通页保留和整体成本 |
| [C4 默认 IDAX](c4/batches/kVXvC4gp/ACCEPTANCE.md) | 对照 [0.5 秒](c4/batches/pHyXVrZU/ACCEPTANCE.md) 与 [2 秒](c4/batches/kVXvC4gp/rollout/terminal.csv) 的后台报告 | 后者单次 8.056 GiB、174.36 秒，独立工程入口 `idax-prepare c4` |
| [C4 原生自动预读](c4/batches/xYcqxhTg/ACCEPTANCE.md) | [直接读取封存尾部](c4/batches/gOuhHhid/ACCEPTANCE.md)和[保存时报告空闲小块](c4/batches/xAnwZB8T/ACCEPTANCE.md)各独立回放一次 | 不加读后回收时，省掉的查询、尾页分配和 RAM 导出如何影响整图成本 |
| [Maven](maven/README.md) | [tdBcsxQa 三图](maven/batches/tdBcsxQa/ANALYSIS.md)和[文件页归因](maven/batches/tdBcsxQa/PAGE_CACHE.md) | 依赖和 JDK 能否跨父快照共享，清缓存后是否出现重复重读 |
| [Maven 早晚分叉](maven/batches/nZFxdK9O/ACCEPTANCE.md) | [nZFxdK9O 受控树](maven/batches/nZFxdK9O/rollout/tree.html)，仅 TVCache | 从准备、编译到交付都能分叉时，内存、构建产物复用和时延怎样变化 |
| [C4 三图试点](c4/README.md) | [rqWPq8JD 缺项验收](c4/batches/rqWPq8JD/ACCEPTANCE.md)，冻结 0/3，回放 0/9 | 为什么打包成功却没有触发保存，PaTR 在何处超时，如何区分程序退出与整条命令退出 |
| [C4 工程图](c4/README.md) | [syh4IqGE 单切点工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)，仅 S 双回放 | 已验证两路交付和回放。该批保存早于打包，没有三系统成本对照 |

## 怎样使用

从仓库根目录执行。`evaluation/run.sh e2e verify c4` 核对 40N9xYUg 的采样与分叉、整组配对、保存、峰值区间及首差。通过表示公开表与本次验收范围一致，包含系统缺项。`evaluation/run.sh e2e verify maven` 分别核对 Maven 的三图批和早晚分叉批。省略任务名时沿用 Maven 入口。C4 的工程图核验见其独立入口。

| 阶段 | 入口与范围 |
| --- | --- |
| 新批采样 | 先读[三图计划](NEXT.md)与[构图规则](../workloads/SAMPLING.md#新三图共用轨迹)。C4 用[逐次决定](../workloads/SAMPLING.md#登记和在线采样)和[离线核验](../workloads/SAMPLING.md#离线核验与冻结)。单题三图，八题全量共 24 图、72 次计时 |
| 准备系统 | 按[构建指引](../setup/README.md)制备。`D` 是仓外系统批次的绝对路径。`evaluation/run.sh e2e "$D" prepare c4`、`prepare maven` 或 `prepare full` 的范围须与本批冻结图一致 |
| 正式对照 | `evaluation/run.sh e2e "$D" run "$D/report"`。仅复算已有回执用 `report "$D/recomputed"`，输出目录须是新路径 |
| 归档 | 任务专用脚本和测试分别放在 `<任务>/scripts/`、`<任务>/tests/`，公开材料放在 `<任务>/batches/<批次>/`。详见[目录约束](AGENTS.md) |
