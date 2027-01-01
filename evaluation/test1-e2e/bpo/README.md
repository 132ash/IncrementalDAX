# 六个 BPO 的端到端回放

[三系统结果](RESULTS.md) · [任务与分叉](WORKLOADS.md) · [采样轨迹](../../workloads/trajectories/README.md) · [构图方法](../../workloads/graphs/README.md) · [验收](ACCEPTANCE.md)

每题一张冻结图，三个系统各回放一次。**AgentENV（A）整组上限 32 GiB，TrEnv-X 同栈代理（S）和 IDAX（I）各 12 GiB。** 所有系统每台 VM 1 vCPU、4 GiB，末波四路并发。表中为整图墙钟秒数，含保存、恢复和终验，模型等待为零。

| 任务 | A | S | I | 每系统终验通过 | 逐项数据 |
| --- | ---: | ---: | ---: | ---: | --- |
| [Maven](maven/) | 299.21 | 286.51 | 282.14 | 5/5 | [成本](maven/cost.csv) · [内存](maven/memory.csv) · [保存](maven/saves.csv) |
| [fastText](fasttext/) | 597.95 | 577.10 | 578.99 | 0/5 | [成本](fasttext/cost.csv) · [内存](fasttext/memory.csv) · [保存](fasttext/saves.csv) |
| [C4](c4/) | 207.49 | 170.60 | 173.17 | 5/5 | [成本](c4/cost.csv) · [内存](c4/memory.csv) · [保存](c4/saves.csv) |
| [Cython](cython/) | 263.59 | 258.26 | 258.25 | 5/5 | [成本](cython/cost.csv) · [内存](cython/memory.csv) · [保存](cython/saves.csv) |
| [Xarray](xarray/) | 139.32 | 132.57 | 132.49 | 5/5 | [成本](xarray/cost.csv) · [内存](xarray/memory.csv) · [保存](xarray/saves.csv) |
| [PDF.js](pdf/) | 631.85 | 611.37 | 608.54 | 1/5 | [成本](pdf/cost.csv) · [内存](pdf/memory.csv) · [保存](pdf/saves.csv) |

18 份回放全部与冻结预期一致。fastText 的五份提交未达准确率要求，PDF.js 仅主干通过。失败终点保留在时间和内存统计中。数据跨批复用，单轮、不同内存上限，不能据此推断等预算下的稳定收益。

每题一套 `cost.csv`、`memory.csv`、`saves.csv` 和 `source.json`。来源文件记录采样号、S/I 登记、实际执行批号和公共配置。见[核验与复算命令](../README.md)和[回放指引](../../workloads/REPLAY.md)。
