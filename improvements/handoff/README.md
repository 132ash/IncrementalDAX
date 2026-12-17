# 从首次写登记到定向回收

[原计划](../../evaluation/optimization/opt19/NEXT_PLAN.md) · [验收](results/ACCEPTANCE.md) · [机制](results/MECHANISMS.md) · [整体收益](results/RESULTS.md) · [复算](results/MEASUREMENTS.md)

在 ext4 buffered write 路径中，R 登记本代修改过的文件范围。W 在真实写回时补充可用映射提示，配合紧凑传输缩小候选枚举范围。过期、容量不足或布局不安全时按已有路径回退。受控试验中 41 个完整页避免复制旧值，冻结时仍全部写回，原地址又在 RAM 层保留 164 KiB。详见[受控对照](../evidence/README.md)。

本阶段分别处理冻结时集中排脏和 RAM 重复保存。B 把一部分 I/O 提前到工具执行期间，T 在成功安装 DAX 后消除旧 RAM 正文。二者均保留原有 blk 正文写入。已有投入支持保留为实验开关。

[scripts](scripts/) 仅保留本阶段对早期归档的重读分析。[tests](tests/) 负责已发布表格与历史事件窗口的核账。新的片段执行和计量共用 [checkpoint](../../evaluation/checkpoint/README.md)。

要获得原位封存收益，目标页必须在提交目标正文之前有可验证的独立持有者。guest 的文件 folio 和宿主匿名后备要同时解除可写别名。父进程退出后，同代 DAX、直接块读与普通文件读需要得到一致内容，并且不能由普通 RAM 快照重复保存。只核对子代的 PFN 相同无法证明来自原写入页。这些条件转入[原页所有权计划](../page-cache-ownership/README.md)。
