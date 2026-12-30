# 八个任务中，哪些行为由 GPT 决定？

当前 [24 张冻结图](../../../../evaluation/workloads/graphs/branch-gpt/digests.csv)来自 EPCC `gpt-6.1-sol` 在真实 VM 中的受控探索。每个任务各有一张 BPO、离线 TVCache 和 PaTR 图。**研究者指定必须生成的文件和后继读取规则。GPT 根据工具反馈和过程分选择参数，部分参数会改变实际读取范围。** 这组实验能比较两系统执行相同操作的成本，无法估计开放式 Agent 自然产生这些读写模式的频率。

[测试方法](METHOD.md) · [性能与收益来源](PERFORMANCE.md) · [采样验收](results/ACCEPTANCE.md)

## 输入、目标与后继访问

六个数据任务分四批写出中间产物，下文称为“发布”。每次求解使用截至当时各批数据中的指定部分。两个代码任务改为分阶段查看源码、尝试补丁和检查行为，作为低增量写入对照。

| 来源与任务 | 工具固定的产物和访问方式 | GPT 可探索的选择 |
| --- | --- | --- |
| [C4](../../../../evaluation/workloads/tasks/c4/c4_release.py) 语料切包 | 写训练块、验证块及清单。读取累计验证块，平衡两个读取方的负载 | 清单合并或拆分，切包方向、均衡或递归二分，传输上限 |
| [Maven](../../../../evaluation/workloads/tasks/maven/explore.py) 离线镜像 | 从 Log4j2 镜像中的 JDK 和 Maven 仓库生成大小文件流。对小文件流切包，权衡请求数和最大重传量 | 小文件阈值、切包算法和包大小上限 |
| [DistilBERT](../../../../evaluation/workloads/tasks/hf/explore.py) 权重量化 | 导出 FP32 权重分片。选位置嵌入和六个注意力查询矩阵做 INT8 标定，衡量重构误差 | 矩阵布局，按行、列、张量或行组标定，截断比例 |
| [Tokens](../../../../evaluation/workloads/tasks/tokens/explore.py) 文本重合检索 | 解包依赖，为 OpenThoughts 的 1,000 条回答写正文和 16 字节窗口索引。读取抽中的同题与同域异题样例，判断文本重合 | 排序算法、查询步长和匹配阈值 |
| [Retail](../../../../evaluation/workloads/tasks/retail/explore.py) 非空约束推断 | 将 dbt 零售数仓的 DuckDB 表导出为逐行 JSON 和行索引。抽样推断约束，用留出的尾部行检查 | 训练行顺序、抽样位置和每表行数预算 |
| [SQLite](../../../../evaluation/workloads/tasks/sqlite/explore.py) 比赛预测 | 从 SQLite_494 归档八个赛季并建立首发表。每两个赛季为一组，查询首发记录，用前一季估计后一季胜平负 | 按球员或比赛建索引或省略索引，评分方式和先验强度 |
| [Django #16819](../../../../evaluation/archive/workloads/tasks/agent_code.py) 迁移优化 | 查看迁移源码，检查添加和删除索引操作能否抵消，并保留无关操作 | 查看位置，模型名和索引名的匹配条件 |
| [Xarray #6992](../../../../evaluation/archive/workloads/tasks/agent_code.py) 坐标修复 | 查看索引实现，检查 `reset_index` 后变量数量与坐标归属 | 查看位置，候选坐标集合和过滤规则 |

表中列出[数据参数](../../../../evaluation/archive/workloads/tasks/agent.py)和[求解算法](../../../../evaluation/archive/workloads/tasks/branch.py)的总体范围。[调度器](../../../../evaluation/archive/workloads/branching.py)会固定部分前缀，并给并行试解分配不同的候选子集。两项代码任务都从固定的 `HEAD` 重建单文件补丁，运行指定行为检查。终验核对产物和反馈，不能据此报告完整测试套件通过率。

## C4 为什么会有大量写后转冷的数据？

[发布脚本](../../../../evaluation/workloads/tasks/c4/c4_release.py)把 9,898 个输入文件排序后分成四批。每批都生成 `train-{i}.bin` 和 `valid-{i}.bin`。按文件名的 SHA-256 值对 10 取余，余数为 0 的记录进入验证块。该规则按文件分配，字节比例取决于记录大小。GPT 选择的 `flat` 或 `split` 只影响 JSON 清单，两种布局都会写出两类二进制文件。

在 [C4 BPO 图](../../../../evaluation/workloads/graphs/branch-gpt/c4-branch-bpo.json)中，第一个切点已发布 389.25 MiB 主体数据。下一次求解只读其中 41.55 MiB 的验证流。后续分支会再次读取这些验证记录，训练块的正文在切包阶段不再使用，终验只检查其文件大小。**这部分冷数据由任务设计产生。**

| BPO 主干 | 四批发布的主体 | 最后一次求解读取的主体 | 占发布量 |
| --- | ---: | ---: | ---: |
| C4 训练流与验证流 | 779.59 MiB | 83.52 MiB | 10.71% |
| Maven 大小文件流 | 603.90 MiB | 44.53 MiB | 7.37% |
| DistilBERT 权重 | 255.41 MiB | 15.00 MiB | 5.87% |

见[逐图数据](results/evidence.csv)。以上三项可从本批工具反馈核对。分母只计主干各批发布的主体，分子只计主干最后一次求解消费的字节，均排除清单、打分和终验。Maven 的比例随模型选择的小文件阈值变化。比例不能直接换算为缓存失效率、物理读量或跨 VM 共享率。

## 如何判断探索是否充分

[采样核账](results/sampling.csv)中，同图完整路径两两比较，最终求解命令相同的比例在数据任务为 82/330，代码任务为 104/110。不同的试解历史可以收敛到同一命令。例如 C4 的 BPO 和 TVCache 各只有一种最终产物，即使中间尝试了不同的切包方法。DistilBERT 的 TVCache 有七种最终命令和八种最终产物。

讨论多样性时，可以分别看过程选择、实际交付物和读取的文件范围。GPT 改变切包上限时，验证流的分组可能改变，读取的验证记录仍然相同。这会影响怎样解释重复访问。
