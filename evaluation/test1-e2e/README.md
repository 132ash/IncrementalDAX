# test1-e2e · 真实工具轨迹上的内存对照

[目录约束](AGENTS.md) · [采样](../workloads/SAMPLING.md) · [系统回放](../workloads/REPLAY.md) · [后续方向](NEXT.md) · [目录验收](ACCEPTANCE.md)

新批次采样和回放均固定每台 VM 1 vCPU、4 GiB。回放移除模型等待，参考[等待与规格](../workloads/REPLAY.md#模型等待与单机规格)。同一张冻结图在 S、D、I 上执行，分别核对保存时导出的 RAM、分叉后同版文件页的物理副本，以及整组内存和时延。每个任务有独立入口，数据按采样或复测批次保存。

| 任务 | 已有证据 | 可以回答的问题 |
| --- | --- | --- |
| [Maven](maven/README.md) | [tdBcsxQa 三图](maven/batches/tdBcsxQa/ANALYSIS.md)和[文件页归因](maven/batches/tdBcsxQa/PAGE_CACHE.md) | 依赖和 JDK 能否跨父快照共享，清缓存后是否出现重复重读 |
| [Maven 早晚分叉](maven/batches/nZFxdK9O/ACCEPTANCE.md) | [nZFxdK9O 受控树](maven/batches/nZFxdK9O/rollout/tree.html)，仅 TVCache | 从准备、编译到交付都能分叉时，内存、构建产物复用和时延怎样变化 |
| [C4](c4/README.md) | [syh4IqGE 单切点工程图](../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)，仅 S 双回放 | 已验证两路交付和回放。还没有父代大分片被多个后继共读的证据，也没有三系统成本对照 |

## 怎样使用

从仓库根目录执行。`evaluation/run.sh e2e verify maven` 分别核对 Maven 的三图批和早晚分叉批，检查表摘要、切点、回执配对与结果。省略任务名时当前只核对已发布的 Maven 实例。C4 的工程图核验见其独立入口。

| 阶段 | 入口与范围 |
| --- | --- |
| 新批采样 | [登记、在线采样](../workloads/SAMPLING.md#登记和在线采样)与[离线冻结](../workloads/SAMPLING.md#离线核验与冻结)。单题三图使用 `--pilot maven` 或 `--pilot c4`，八题另行登记全量 24 图 |
| 准备系统 | 按[构建指引](../setup/README.md)制备。`evaluation/run.sh e2e "$D" prepare maven`、`prepare c4` 或 `prepare full` 的范围须与本批冻结图一致 |
| 正式对照 | `evaluation/run.sh e2e "$D" run "$D/report"`。仅复算已有回执用 `report "$D/recomputed"`，输出目录须是新路径。`D` 是仓外系统批次的绝对路径 |
| 归档 | 任务专用脚本和测试分别放在 `<任务>/scripts/`、`<任务>/tests/`，公开材料放在 `<任务>/batches/<批次>/`。详见[目录约束](AGENTS.md) |

S 为保留普通缓存与父 RAM 写时复制的 TrEnv-X 同栈代理。D 在同栈一致性确认后、RAM 导出前清除可回收普通文件页。I 使用 IDAX 的索引交接和增量映射。三组均以真实工具执行。工程图、受控树和原始实采图单独说明，未配对的页保留为未知。
