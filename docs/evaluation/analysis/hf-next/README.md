# 父 VM 恢复与 RAM ZERO 验证记录

[已完成内容](../../../direction/已完成内容.md) · [只读复核脚本](../../../../evaluation/ablation/analysis/hf_audit.py)

以下为历史 HF TVCache 回执。两组输入均改写过原任务的命令，外部下载已停用。保留数据用于核对父路调度和 ZERO，不能据此推断自然负载的收益。

| 本机批次 | 验证内容 | 整图 | 切点 |
| --- | --- | --- | --- |
| [hf-next](baseline/cases.csv) | 原地续跑与旧父退出后恢复，分别为 3 和 6 次物理恢复 | [12 组](baseline/metrics.csv) | [36 次](baseline/cuts.csv) |
| [hf-zero](zero/cases.csv) | 逐页读回判零，保存时间增加 7.73% | [1 组](zero/metrics.csv) | [3 次](zero/cuts.csv) |
| [hf-zero-pte](zero-pte/cases.csv) | 当前页表判定，保存时间减少 3.46% | [1 组](zero-pte/metrics.csv) | [3 次](zero-pte/cuts.csv) |

两版 ZERO 均与基线中同一张图的 `stream / restore / C` 比较。每组只运行一次。下载等待与分支重叠不同，当前版整图墙钟增加 16.64%。

[独立重用验证](../../../../evaluation/ablation/probes/hf_reuse.py)中，8,192 个交接页的旧地址有 7,168 个写入显式 ZERO，674 个被新匿名区重用且保留正文。恢复后 32 MiB 逐字节一致。原始记录位于 `evaluation/.artifacts/ablation/hf-zero-pte/probes/reuse-01/`。
