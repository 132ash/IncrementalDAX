# 总体性能

最新比较覆盖 Prettier #6604、Sphinx #7590、Xarray #6992，分别执行 GRPO、BPO、并发 TVCache，以及 4 / 7 条终态轨迹，共 **18 个场景**。每场景按 OverlayBD→IDAX、IDAX→OverlayBD 各测一对，共 72 个正常样本；另有 36 个详细 I/O 样本。

工具命令来自固定的真实 Agent 轨迹，运行时间覆盖沙箱和命令执行。模型推理不在回放区间内。GRPO 独立执行各路径，BPO 复用两个切点，TVCache 按公共前缀树分叉；具体轨迹见[任务与策略](../../idaxfs/performance/WORKLOADS.md)。

## 总体变化

下表按各场景双方两次测量中位数比较；降低表示 IDAX 成本较小。

| 指标 | IDAX 相对 OverlayBD | 场景 |
| --- | --- | --- |
| 总内存 PFN 并集 | 降低 11.0%–42.9% | 全部 18 个 |
| 文件缓存物理并集 | 降低 51.1%–79.7% | 全部 18 个 |
| 单 child 平均 restore 时延 | 降低 13.5%–35.9% | 全部 12 个分支场景 |
| 工具累计墙钟 | −15.1% 至 +1.6% | 9 / 18 个下降 |
| 工具 CPU | 增加 2.0%–15.9% | 全部 18 个 |
| 保存前处理累计时间 | 1.41–5.59 倍 | 12 个分支场景 |
| 完整快照保存累计时间 | 0.90–1.09 倍 | 12 个分支场景 |

共享减少文件缓存和恢复时需加载的 RAM，同时增加来源查询、映射与共享交接工作。完整保存包含前处理、RAM/device 保存、根盘和元数据同步。时延边界及 148.1 / 26.5 ms 示例见[checkpoint 与 restore](NATIVE-CHECKPOINT.md)。

![IDAX / OverlayBD 指标比值](../../idaxfs/performance/data/comparison.png)

低于 1 表示 IDAX 的耗时或占用更小。GRPO 不执行中途保存和 restore。[SVG](../../idaxfs/performance/data/comparison.svg)。

## 七条轨迹的代表场景

时间与内存均按 **IDAX / OverlayBD** 排列。工具累计时间将并行命令分别求和，任务墙钟包含启动、保存、恢复与调度。

| 任务与策略 | 工具累计 s | 任务墙钟 s | 总内存 MiB | 平均 restore ms |
| --- | ---: | ---: | ---: | ---: |
| Prettier GRPO | 70.641 / 83.215 | 18.570 / 20.941 | 3307.2 / 3783.1 | 不适用 |
| Prettier TVCache | 38.191 / 37.895 | 20.638 / 21.036 | 3993.7 / 4836.6 | 328.7 / 420.8 |
| Sphinx BPO | 28.721 / 28.503 | 21.473 / 21.930 | 3109.7 / 4257.6 | 325.9 / 402.3 |
| Xarray BPO | 143.313 / 142.476 | 67.497 / 66.844 | 4981.4 / 8694.8 | 388.3 / 530.5 |
| Xarray TVCache | 142.578 / 142.937 | 55.422 / 55.947 | 4970.2 / 8699.5 | 394.3 / 595.6 |

全部 18 场景、保存分项、峰值、积分及 I/O 见[完整结果](../../idaxfs/performance/RESULTS.md)。原值保存在 [samples.csv](../../idaxfs/performance/data/README.md)，中位数、最小值和最大值保存在 [summary.csv](../../idaxfs/performance/data/summary.csv)。

## 关键机制实验

以下为 IDAX 内部机制比较，比较对象在每行明确列出。它们解释当前实现的收益与成本。

| 机制与实验 | 结果 | 配对数 |
| --- | --- | ---: |
| 当前集合查询相对历史扫描：10,000 个历史文件、100 个待交接文件 | 查询 36.750→1.901 ms；checkpoint 139.149→53.430 ms | 1 |
| 紧凑窗口与短期 read：分散七 VM，相对按原来源位置登记 | mmap 描述 40→0.5 MiB/VM；总 PFN −13.97%；完整区间 CPU −37.45%；冷 mmap guest CPU +59.96% | 2，反向顺序 |
| 增量共享：父＋三个 child，新建 32 MiB 后，相对仅基础层共享 | PFN 1323.563→1267.074 MiB；child 首扫 626.007→164.673 ms；首次 checkpoint 88.172→121.055 ms | 1 |
| 增量索引：随后每代覆盖 64 KiB，保留第 1 代及最新两代 | 第 8 / 32 代 checkpoint 25.429 / 27.761 ms；各写 9 个索引节点；额外正文复制和 GC 积压均为 0 | 1 |

数据：[范围查询](../../idaxfs/performance/data/mechanisms/README.md)、[映射窗口](../../idaxfs/performance/data/mechanisms/README.md)、[增量共享](../../idaxfs/performance/data/mechanisms/README.md)、[窗口/read 消融](../../idaxfs/performance/data/mechanisms/README.md)。

## 环境与适用范围

物理 CPU 为 Xeon 8562Y+，24 个物理核固定 2.8 GHz。L1 为 24 vCPU / 24 GiB，每个沙箱为 2 vCPU / 3 GiB，KSM 关闭；每次运行一个样本，场景内部按策略并发。双方使用相同输入、资源配额和 durable FLUSH/FUA，保留终态沙箱及实际分叉快照至观察完成。

当前结果描述这三项固定命令回放和对应分支形状。部署容量还取决于私有工作集、共读比例、快照寿命与推理调度。设计选择及成本关系见[取舍](TRADEOFFS.md)，重跑和复算见[实验指南](../../idaxfs/performance/TESTING.md)。
