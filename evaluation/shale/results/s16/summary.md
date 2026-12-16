# IDAX 与本地 Shale 原型

冻结 6 张图，18 次回放通过核验，6 张完成三方配对。
仅报告本机原型。每组一次，未估计方差。负节省率表示 IDAX 开销更高。

| 图 | 对照 | 峰值节省 | GiB·s 节省 | 墙钟节省 | 终验一致 | 公共反馈一致 |
|---|---|---:|---:|---:|---|---|
| pdf-bpo | shale-seal | 16.1% | 10.1% | -8.9% | 是 | 是 |
| pdf-bpo | shale-blk | -18.9% | -25.8% | -2.6% | 是 | 是 |
| pdf-tvcache | shale-seal | 24.5% | 29.7% | -2.2% | 是 | 是 |
| pdf-tvcache | shale-blk | -4.2% | 11.7% | 5.7% | 是 | 是 |
| pdf-beam | shale-seal | 12.3% | 11.3% | -4.5% | 是 | 是 |
| pdf-beam | shale-blk | -12.3% | -7.7% | 4.3% | 是 | 是 |
| cython-bpo | shale-seal | 22.4% | 28.8% | 1.6% | 是 | 是 |
| cython-bpo | shale-blk | -11.0% | -17.0% | 1.7% | 是 | 是 |
| cython-tvcache | shale-seal | 33.7% | 42.7% | -2.3% | 是 | 是 |
| cython-tvcache | shale-blk | -12.8% | 2.4% | 2.3% | 是 | 是 |
| cython-beam | shale-seal | 33.4% | 23.1% | -6.6% | 是 | 是 |
| cython-beam | shale-blk | 0.6% | -18.1% | -6.4% | 是 | 是 |

绝对值见 metrics.csv，按物理恢复分列的阶段见 cuts.csv。同一快照的保存与写入会在多行重复，不能按行求和。失败回执见 attempts.csv。
