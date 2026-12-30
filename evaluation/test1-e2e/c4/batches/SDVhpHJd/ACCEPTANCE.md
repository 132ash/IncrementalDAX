# C4 BPO 共享读取版单组复测

2026-12-30 · Codex · 仓库基线 `9f240eb2` 及本机改动 · [结果与回退分析](ANALYSIS.md) · [精简表](rollout/)

**执行和正确性通过 1/1，保留实验选项，未达到可推广的综合效果。** 应用户要求，对[共享读取阶段](../../../../../improvements/shared-reads/results/ACCEPTANCE.md)的最终内核单独计时一次。峰值相对 D 低 10.78%，墙钟增加 61.42%，内存时间积增加 54.86%。[原计划](../../../NEXT.md)和[原三图 3/9 结果](../40N9xYUg/ACCEPTANCE.md)不变。

## 范围与输入

- 独立批 SDVhpHJd。复用 40N9xYUg 的三图冻结包和原系统批 gVrjN825 的 D 与旧 I。未重采模型，未重跑 S、D、旧 I、PaTR、TVCache、单后缀或页诊断。两份旧成本从原始无探针回执重新核验。
- [任务专用检查](../../../../workloads/tasks/c4/shared_reads.py)和[单组执行及复算](../../scripts/shared_reads.py)只接收指定原图的完整 C 路径、indexed 交接、独立批次目录和登记。沿用三图审核、[冷态检查](../../../../setup/experiment/readiness.py)、真实反馈比对、[成本核算](../../../../workloads/common/replay/cost.py)和[回执审核](../../../../workloads/common/replay/receipts.py)。正式入口仍要求原构建。
- 1 vCPU、4 GiB 每 VM，NUMA 0、CPU 8 至 54 偶数核，整组上限 12 GiB，无交换，最多四路并发，`--wait zero`。启动前连续 20 个一秒平稳区间，后备驻留为零。buffered、guest expedited，`C --handoff indexed`，核验 `handoff_mode=3`、`discard_handoff=Y`、`clear_cache=N` 和零次清除。D 为原 S 构建启用显式清除。
- 原批制备层已释放。新批按原镜像重新制备，核验镜像清单、转换配置、层名和大小、非内核制品，以及本批制备组内后备硬链接。两批的设备、文件号和修改时间组合不同，不能声称复用同一物理后备或已逐字节核对旧文件。只报告跨批单次观察。

| 输入或证据 | SHA-256 |
| --- | --- |
| 冻结 BPO | `4dcd9e11f6b566ef362196cf92adaac8111dd1ec269d30e7e1c1588a3b8ac524` |
| C4 镜像清单 | `1dad534453ffa0239165947b64bf9eb78ae1ed7ffde7c15d7f3c9977fdfcc32f` |
| 原 D 和旧 I 的构建 | `0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548` |
| 新 I 构建 | `4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e` |
| 新 I 原始结果 | `e8a2de55b33945a1d110755c816974be4da3088ef941731cf4b078caaca8a2fe` |

## 判定与复核

27/27 份原始反馈精确匹配，含 T6 原有的退出码 1。完成 17 个工具、5 路交付及终验，全部终验通过。两次保存，父退出后恢复，核验版本、分支、RAM 层、FLUSH、读回值、回收屏障、冷态、时间区间、峰值和服务释放。无触顶、OOM、重试或排除组。

[整组表](rollout/cost.csv)与[保存表](rollout/saves.csv)用 `r1/D` 和 `r1/I` 标记原回执，`trial/I` 标记单组复测。其他表以 `shared` 标记新 I。[差额表](rollout/delta.csv)按参照减新 I，正数表示节省。物理页共享只在[独立机制样例](../../../../../improvements/shared-reads/results/pages.csv)测量。

仓内运行 `evaluation/run.sh e2e verify c4` 校验[摘要](rollout/SHA256SUMS)和数据。原机以 `Y`、`D` 分别指向独立复测批和原系统批，`OUT` 为仓外新目录，执行下列命令可只读复算。

~~~bash
evaluation/run.sh e2e "$Y" shared-reads-report "$D" "$OUT"
sudo -n diff -ru evaluation/test1-e2e/c4/batches/SDVhpHJd/rollout "$OUT"
~~~

本次制备采用[构建说明](../../../../setup/README.md#idax-共享读取实验)中的安装。统一入口 `shared-reads-prepare c4` 对应校验三图、写入新清单、初始化 seed 并独立制备。复测使用 `shared-reads-run ORIGINAL_BATCH` 对应的[同一执行器](../../scripts/shared_reads.py)，锁定新旧构建和图摘要后才启动。目录和登记只能创建一次，复算不调用执行器。

## 取舍与清理

默认保留原 clear。只有能同时维持源页不私有化并改善私有区间小块读和首反馈时，才考虑另一轮系统对照。已校验统一入口、C4 任务、回放、清缓存限制和目录回归。未跑 Maven、历史全量或重复正式计时。未改变其他任务协议或正式组次。

本批 VM、进程、快照、挂载、ublk、句柄和映射均释放。核对服务清理和 15 个共享后备及私有元数据的链接归属后删除运行层和制备层，停止本批启动的镜像服务，撤销临时 ACL。冻结包、登记、原始回执、时序和复算输入保留在仓外私有目录。
