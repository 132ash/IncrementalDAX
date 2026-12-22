# 评测口径

当前入口为 [evaluation](../../evaluation/README.md)。[负载与采样](../../evaluation/workloads/README.md)描述选型和输入。[状态清单](../../improvements/STATUS.md)区分常规与实验开关。[验收记录](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)给出保留决定。

| 要回答的问题 | 核对内容 |
| --- | --- |
| 应用有多少共享机会 | [逻辑修改与重读](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。分开统计字节、修改页、尾页和自然重读 |
| 机制是否生效 | [冻结与 RAM 核验](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。分别报告实际安装、排他失败、确认、ZERO、地址复用、样本外未知量 |
| 整体是否获益 | [同图绝对值与相对变化](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。整组 cgroup 峰值、平均 GiB、GiB·s、CPU 和墙钟，与快照新增字节分列 |
| 结果怎样复核 | [测量窗口与配对](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。区分上游与集成版的确认语义、构建及探针状态 |

独立文件系统和嵌套宿主的[机制结果](../design/07-evaluation-results.md)另列。历史计划中的任务、选择门槛和命令仅描述当时设计，最新执行方式以评测入口为准。
