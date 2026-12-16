# 四路搜索中的增量文件共享

**当所有后继已共享父机 RAM 快照时，把运行期文件映射为可共享的只读页，还能省多少内存？** 本轮只比较 PDF.js 与 Cython。两个独立批次各完成 6 张冻结图、18 次有效回放，每图每系统一次。

| 结果 | IDAX 的主要观察 |
| --- | --- |
| [b16 · Static DAX 与上游](results/b16/README.md) | 相对 Static DAX，六图峰值均值高 0.88%，积分低 2.42%，墙钟短 2.51%。[积分分解与瓶颈](results/b16/README.md#积分为什么下降)显示收益集中在 PDF.js 多轮图 |
| [s16 · 本地 Shale 原型](../shale/results/s16/README.md) | 相对 blk，积分高 3.89%。相对 Seal，积分低 22.42%，墙钟长 4.55%。另有一次失败留档 |

[复算与复现](RUNBOOK.md#4-归档与公开复算) · [离线测试和字段](tests/README.md) · [逐图绝对值](results/b16/results.md) · [机制对照](../shale/src/README.md#机制重合度)

## 1. 按产物和分叉位置筛选负载

[上一轮切点](../../docs/evaluation/results/FAIR-RESULTS.md#切点与后继访问)早于主要写入。本轮在原版 AgentENV 上整组采样，每台 VM 使用 2 vCPU、8 GiB。按采样顺序取首张有证据的图，同时保留早分叉、重建和低复用对照。先冻结选择，再查看性能。失败、补采原因和历史占位保留在[采样台账](results/b16/sampling.csv)，范围外任务不计覆盖率。

- [PDF.js #20957](../workloads/tasks/mozilla__pdf.js-20957/manifest.json) 从离线缓存安装依赖，跟踪后继调用 gulp 加载的版本，以 [API 回归测试](../workloads/tasks/mozilla__pdf.js-20957/validator.json)终验。
- [Cython 扩展](../workloads/tasks/build-cython-ext/manifest.json) 原地编译 pyknotid，跟踪后继实际导入的扩展，区分沿用与重编译，以 [NumPy 和扩展测试](../workloads/tasks/build-cython-ext/validator.json)终验。

[产物证据](results/b16/artifacts.csv)要求生成命令、切点和至少两个不同后继加载同一版本的工具事件。只在评分或终验中读取、各路独立生成相同哈希均不算继承。六图中五张符合，Cython TVCache 保留为早分叉对照。

| 策略 | 采样和四路恢复 |
| --- | --- |
| TVCache | 四条独立冷启动轨迹可参考历史命令。按实际命令、反馈和 shell 状态[离线合并](../rollout/offline_prefix.py)。每个公共前缀保存一次，原路和子树代表同点并发恢复，允许嵌套 |
| BPO | 预定第二轮末保存主干和对话。先恢复主干，待其终验、退出后，再从同一快照并发恢复三路。只从并发三路中认定读者 |
| 多轮选型 | 首轮四路冷启动，按[公开检查](profiles/stage_checks.json)通过数选一条可继续路径，同分按编号。每轮保存胜者，下一轮从该点并发恢复四路，最多八轮，终验只判终止路径 |

## 2. 从真实搜索测量共享机会

[三套配置](../rollout/backends.py)共用冻结的命令、反馈依赖、评分与终止顺序。A 为[上游 AgentENV](../../IDAX_sandbox/config/agentenv-fair.lock.json)。S 与 C 共用集成构建、RAM CoW、增量封层和显式 ZERO。

| 组别 | 基底 DAX | 增量 DAX | 保存时主动交接 |
| --- | --- | --- | --- |
| S · Static DAX | 开 | 关 | 关 |
| C · IDAX | 开 | 开 | 开 |

- [同点恢复](../rollout/replay/parent.py)要求旧父 VM 先退出，每个后继从同一有序 RAM 后备恢复并使用独立写层。BPO 还核对跨时段的快照身份。
- 按[公平性协议](../ablation/FAIR.md)在同一宿主关闭 KSM，统一 DAMON 回收、页报告和根盘正文 Direct I/O。每图从镜像零驻留开始，图内保留自然缓存。模型等待归零，保存后停留 100 ms。墙钟覆盖启动、旧父退出、恢复排队、重连、终验和回收。
- [回放矩阵](matrix.py)轮换三组顺序。[报告](analysis/report.py)按图配对宿主 cgroup 峰值、内存积分、墙钟和 I/O，另列[逐切点](results/b16/cuts.csv)保存与物理恢复。任务失败计入分母，系统故障单列。

## 3. 只保留显式 RAM ZERO

S 与 C 锁定同一版 [Firecracker 导出器](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc)。旧脏位仍在时，仅对已丢弃、已替换为匿名映射且暂停后页表项仍为空的私有文件页写显式 ZERO，以覆盖父层旧值。重用页和证据不足的页保留正文。详见[导出规则](../../IDAX_sandbox/docs/architecture.md#显式-ram-zero)。本批固定开启，未单独估计 ZERO 的收益。

## 4. 独立对照 Shale-Seal 和 Shale-blk

[独立实验](../shale/README.md)只读复用冻结图与输入，重新测量 IDAX、blk 与 Seal。各自在 s16 内配对，单列产物命令、保存和退出耗时。原型与论文实现的区别见[接入边界](../shale/src/README.md)。
