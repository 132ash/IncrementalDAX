# 六题三图回放

[BPO](bpo/README.md) · [PaTR](patr/README.md) · [TVCache](tvcache/README.md) · [只读计划](SIX_TASKS_THREE_GRAPHS.md) · [复算口径](../workloads/REPLAY.md)

已核对 18 份 BPO 原观测，新增 36 份回放观测。每格是一张冻结图在一个系统上的一次整图回放。A 为上游 AgentENV，S 为 TrEnv-X 同栈代理，I 为 IDAX。图和结果按策略、任务存放。

## 54 格主表

每格依次为 **峰值内存 GiB / 平均内存 GiB / 工具时延 ms / 内存积分 GiB·s / 整组上限 GiB**。平均内存按整图时间加权，等于内存积分除以整图墙钟秒数。工具时延取实际执行的 TOOL 事件耗时的算术平均，包含非零退出，排除模型等待、保存、恢复和终验。并发工具分别计时。点击格内数据可查墙钟、工具 P95 和完整精度。终验列按每个系统计。

| 任务 | 图 | TOOL | 终验 | A | S | I | 状态与来源 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| [Maven](bpo/maven/README.md) | BPO | 121 | 5/5 | [7.963 / 5.266 / 4200.383 / 1575.578 / 32](bpo/maven/cost.csv) | [6.518 / 4.265 / 4125.210 / 1222.016 / 12](bpo/maven/cost.csv) | [4.977 / 3.014 / 4029.842 / 850.389 / 12](bpo/maven/cost.csv) | 复用 [657e101b](bpo/maven/source.json) |
| [Maven](patr/maven/README.md) | PaTR | 143 | 4/13 | [6.716 / 4.655 / 2514.486 / 855.290 / 32](patr/maven/cost.csv) | [5.678 / 3.730 / 2427.750 / 624.493 / 32](patr/maven/cost.csv) | [4.992 / 2.815 / 2374.069 / 460.802 / 32](patr/maven/cost.csv) | 新测 [1f580816](patr/maven/source.json) |
| [Maven](tvcache/maven/README.md) | TVCache | 77 | 4/4 | [8.634 / 5.455 / 3900.882 / 960.643 / 32](tvcache/maven/cost.csv) | [6.551 / 4.345 / 3834.905 / 727.213 / 32](tvcache/maven/cost.csv) | [5.336 / 3.228 / 3786.715 / 533.361 / 32](tvcache/maven/cost.csv) | 新测 [14b5fe87](tvcache/maven/source.json) |
| [fastText](bpo/fasttext/README.md) | BPO | 29 | 0/5 | [13.363 / 6.184 / 22318.098 / 3697.713 / 32](bpo/fasttext/cost.csv) | [8.096 / 4.246 / 22456.155 / 2450.408 / 12](bpo/fasttext/cost.csv) | [6.656 / 3.836 / 22478.630 / 2221.257 / 12](bpo/fasttext/cost.csv) | 复用 [c312499e](bpo/fasttext/source.json) |
| [fastText](patr/fasttext/README.md) | PaTR | 25 | 0/13 | [8.272 / 6.255 / 32577.481 / 2800.613 / 32](patr/fasttext/cost.csv) | [7.157 / 5.353 / 32213.713 / 2352.497 / 32](patr/fasttext/cost.csv) | [7.185 / 5.275 / 32206.534 / 2318.431 / 32](patr/fasttext/cost.csv) | 新测 [31ec6cb7](patr/fasttext/source.json) |
| [fastText](tvcache/fasttext/README.md) | TVCache | 31 | 0/4 | [14.668 / 8.512 / 25703.090 / 6366.754 / 32](tvcache/fasttext/cost.csv) | [8.121 / 4.707 / 25623.486 / 3381.105 / 32](tvcache/fasttext/cost.csv) | [6.846 / 4.191 / 25661.858 / 3017.372 / 32](tvcache/fasttext/cost.csv) | 新测 [180bbb5a](tvcache/fasttext/source.json) |
| [C4](bpo/c4/README.md) | BPO | 17 | 5/5 | [13.011 / 6.701 / 7302.762 / 1390.363 / 32](bpo/c4/cost.csv) | [9.440 / 4.782 / 5432.757 / 815.835 / 12](bpo/c4/cost.csv) | [8.041 / 3.770 / 5578.372 / 652.819 / 12](bpo/c4/cost.csv) | 复用 [4dcd9e11](bpo/c4/source.json) |
| [C4](patr/c4/README.md) | PaTR | 36 | 12/13 | [11.201 / 5.407 / 6442.964 / 1941.526 / 32](patr/c4/cost.csv) | [8.214 / 3.730 / 4545.558 / 1077.303 / 32](patr/c4/cost.csv) | [7.783 / 3.437 / 4281.763 / 992.177 / 32](patr/c4/cost.csv) | 新测 [44220306](patr/c4/source.json) |
| [C4](tvcache/c4/README.md) | TVCache | 23 | 4/4 | [14.047 / 7.591 / 9545.952 / 1548.581 / 32](tvcache/c4/cost.csv) | [10.589 / 5.941 / 7522.097 / 923.135 / 32](tvcache/c4/cost.csv) | [8.516 / 4.740 / 7443.203 / 746.479 / 32](tvcache/c4/cost.csv) | 新测 [60d4c54b](tvcache/c4/source.json) |
| [Cython](bpo/cython/README.md) | BPO | 143 | 5/5 | [4.974 / 2.886 / 2690.191 / 760.790 / 32](bpo/cython/cost.csv) | [4.132 / 2.423 / 2685.079 / 625.842 / 12](bpo/cython/cost.csv) | [3.593 / 2.101 / 2679.938 / 542.504 / 12](bpo/cython/cost.csv) | 复用 [0ba80208](bpo/cython/source.json) |
| [Cython](patr/cython/README.md) | PaTR | 153 | 10/13 | [4.105 / 3.207 / 3707.493 / 749.168 / 12](patr/cython/cost.csv) | [3.635 / 2.595 / 3685.378 / 584.637 / 12](patr/cython/cost.csv) | [3.669 / 2.466 / 3698.230 / 552.265 / 12](patr/cython/cost.csv) | 新测 [681d51e6](patr/cython/source.json) |
| [Cython](tvcache/cython/README.md) | TVCache | 110 | 4/4 | [6.032 / 3.855 / 2617.985 / 861.679 / 12](tvcache/cython/cost.csv) | [4.912 / 3.210 / 2597.070 / 700.448 / 12](tvcache/cython/cost.csv) | [4.050 / 2.644 / 2601.858 / 574.492 / 12](tvcache/cython/cost.csv) | 新测 [ac6a89f2](tvcache/cython/source.json) |
| [Xarray](bpo/xarray/README.md) | BPO | 64 | 5/5 | [4.080 / 2.802 / 2633.926 / 390.368 / 32](bpo/xarray/cost.csv) | [3.324 / 2.232 / 2576.660 / 295.888 / 12](bpo/xarray/cost.csv) | [3.303 / 2.199 / 2576.394 / 291.294 / 12](bpo/xarray/cost.csv) | 复用 [9592ce0b](bpo/xarray/source.json) |
| [Xarray](patr/xarray/README.md) | PaTR | 72 | 5/13 | [6.242 / 3.801 / 1416.981 / 343.934 / 12](patr/xarray/cost.csv) | [3.169 / 2.140 / 1129.322 / 155.737 / 12](patr/xarray/cost.csv) | [3.263 / 2.061 / 1106.681 / 147.774 / 12](patr/xarray/cost.csv) | 新测 [fd5ad991](patr/xarray/source.json) |
| [Xarray](tvcache/xarray/README.md) | TVCache | 66 | 4/4 | [7.168 / 4.443 / 1848.304 / 303.263 / 12](tvcache/xarray/cost.csv) | [5.521 / 3.340 / 1780.426 / 206.412 / 12](tvcache/xarray/cost.csv) | [5.428 / 3.246 / 1787.462 / 202.329 / 12](tvcache/xarray/cost.csv) | 新测 [0ed2c81e](tvcache/xarray/source.json) |
| [PDF.js](bpo/pdf/README.md) | BPO | 146 | 1/5 | [9.973 / 6.367 / 7626.110 / 4023.274 / 32](bpo/pdf/cost.csv) | [8.319 / 5.194 / 7443.491 / 3175.520 / 12](bpo/pdf/cost.csv) | [8.143 / 4.663 / 7384.592 / 2837.625 / 12](bpo/pdf/cost.csv) | 复用 [ee1e29b8](bpo/pdf/source.json) |
| [PDF.js](patr/pdf/README.md) | PaTR | 234 | 0/13 | [9.783 / 7.099 / 4572.020 / 4992.905 / 32](patr/pdf/cost.csv) | [7.073 / 4.491 / 4477.431 / 3067.684 / 32](patr/pdf/cost.csv) | [6.524 / 4.076 / 4422.419 / 2749.654 / 32](patr/pdf/cost.csv) | 新测 [ea326de2](patr/pdf/source.json) |
| [PDF.js](tvcache/pdf/README.md) | TVCache | 187 | 1/4 | [10.816 / 8.062 / 4755.508 / 3271.711 / 32](tvcache/pdf/cost.csv) | [9.165 / 6.690 / 4643.050 / 2555.042 / 32](tvcache/pdf/cost.csv) | [7.961 / 5.627 / 4674.013 / 2164.471 / 32](tvcache/pdf/cost.csv) | 新测 [32093a4f](tvcache/pdf/source.json) |

所有列出的有效计时均无触顶、OOM 或 OOM kill。BPO 的 A 与 S、I 上限不同，不能换算同预算变化率。PaTR 的终验分母包括剪枝，TVCache 来自本题同批已提交路径，三图不能视作独立解题试验。单轮观测不推断稳定收益。

## 核对与复算

- [BPO 验收](bpo/ACCEPTANCE.md) · [PaTR 验收及首差](patr/ACCEPTANCE.md) · [TVCache 验收](tvcache/ACCEPTANCE.md)
- [命令与采样读写](../workloads/trajectories/README.md) · [图结构](../workloads/graphs/README.md) · [制备与回放](../workloads/REPLAY.md#执行)
- 在仓库根运行以下命令。最后两条需要实验机上的私有原件。

~~~bash
evaluation/run.sh check
evaluation/run.sh e2e asi-summary
evaluation/run.sh e2e asi-memory xarray
sudo -n evaluation/run.sh corpus verify --raw
sudo -n evaluation/run.sh e2e verify --raw
~~~

### 验收记录

公开表与私有原件均核对 18 张图、54 格。保留原 BPO，新增两策略各 18 格。同题跨图复用制备后备，运行层单独释放。批号 `eGmwfY4D` 的 36 份运行释放记录和六份制备释放记录齐全，未发现残留 VM、ublk、挂载、映射或打开的批次文件。实验期间临时启用的本地镜像仓库已还原。失败、补采与独立验证保留在仓外，各题索引链接到相应证据说明。

`evaluation/run.sh test` 6 项、`test rollout` 480 项、`test e2e` 86 项、`test c4` 10 项、`test maven` 47 项通过，套件有重叠。原件复算发现旧 fastText BPO 被误要求提供新图的训练日志登记，已恢复原登记范围并核对全部观测。未跑无关历史全量回归，未增加计时轮次、页级诊断或独立后缀。后续复用见[回放经验](../workloads/REPLAY.md#六题三图回放经验)。
