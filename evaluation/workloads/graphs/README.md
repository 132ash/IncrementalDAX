# BPO 图如何从轨迹构建

[六题索引](../README.md) · [切点与后续工作](../../test1-e2e/bpo/WORKLOADS.md) · [逐步证据](../trajectories/README.md) · [导出与执行](../REPLAY.md)

## 由真实状态分叉

1. 在上游 AgentENV 完成自然主干与终验。Codex 逐步检查命令、反馈、读写、产物版本和后续工作，选择一个或两个完整 TOOL 边界。保存依据、来源、父链、路数和待补路径。工具统计只提供线索。
2. 从干净 VM 重建同一条主干。每到切点就保存，核验父 VM 退出后从该快照恢复主干。主干完成后，在末波恢复四条独立侧枝。每条分支只继承本路祖先的状态和允许的历史。
3. [冻结器](../common/graphs/portable.py)去除等待和反馈正文，将发现主干放入 `natural`，在 `waves` 中只保留一次主干重建和四路续作。保留提交、非零退出和终验失败。三系统执行同一份图，分别生成自己的快照。

以 [Maven](bpo/maven.json) 为例，三个主干段的 TOOL 数为 5、12、20。T5 对应 `trunk0`，T17 对应 `trunk1`。`b0p0`、`b0p1` 从前者恢复，`b1p0`、`b1p1` 从后者恢复。整图共 37 + 24 + 32 + 16 + 12 = 121 次 TOOL。末波结束后释放两个保存点。

## 当前执行版本

[bpo/](bpo/) 每题一份 JSON。`sample` 和 `scope` 给出采样号与登记范围，`image` 和 `digest` 分别标识镜像和冻结图。`paths` 给出分支、父快照、保存点、工具数和终验结果。`passed=null` 表示在此保存，`false` 表示终验失败。`release` 列出该波结束后释放的保存点。

| 轨迹 | 采用的命令 |
| --- | --- |
| [Xarray](../trajectories/bpo/xarray.jsonl) | `b0p2` T9 在指定目录查找 dataset.py，限深 7。内容搜索限深 5，仅扫描 Python、patch 和 diff 文件 |
| [Cython](../trajectories/bpo/cython.jsonl) | `b1p0` T3 两个管道用 `sed -n` 读到末尾，分别显示 80、120 行，要求退出 0 |

[轨迹](../trajectories/README.md)与三系统结果对应同一执行版本。实验机的原始采样记录用于核对决策和读写来源。C4 在同题三图登记内选取 BPO，导出时需要完整登记。其余五题单图登记。
