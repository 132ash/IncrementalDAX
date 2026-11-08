# 当前实现的关键结果

第 18 轮完成常驻分块发布、ublk 与异步提前写出、版本化紧凑 memory 协议。按阶段验证后完成三个最终配对，15 个 VM 样本均通过内容核对，性能验收门槛全部通过。

| 指标 | IDAX | OverlayBD |
| --- | ---: | ---: |
| 1 / 4 线程同步写吞吐，MiB/s | 286.83 / 394.37 | 256.00 / 262.71 |
| 1 / 4 线程 fsync p95，ms | 12.44 / 49.10 | 15.92 / 55.52 |
| 256 MiB pwrite durable 暂停，ms | 427.36 | 775.55 |
| 256 MiB pwrite memory 暂停，ms | 34.05 | — |
| memory 请求至持久确认，ms | 236.63 | — |

memory seal 后发布为 0.94 ms，新增索引节点 2,257，热路径全量加载 0；PREPARED 为 335 字节，暂停内 Q 创建 0。首次准备为 1,070.97 ms。

写入开始至持久确认：IDAX durable 1,178.30 ms、memory 988.82 ms、OverlayBD 893.83 ms。应用写入阶段中位数为 726.77、779.30、115.06 ms。分项及全部样本见[第 18 轮结果](../performance/18-checkpoint-pipeline/docs/RESULTS.md)。

Rust 全套、54 项 Python、两代/重启、P→Q 依赖和相关 KASAN/KCSAN 检查通过。额外 mmap 压力与普通 ext4 对照中的内核 KCSAN 报告单列于[验证记录](../performance/18-checkpoint-pipeline/evidence/validation/summary.json)。

[实现与改动](../performance/18-checkpoint-pipeline/docs/IMPLEMENTATION.md) · [测试复现](../performance/18-checkpoint-pipeline/docs/TESTING.md) · [原始证据](../performance/18-checkpoint-pipeline/evidence/README.md)

读、混合访问和双消费者共享结果见[第 17 轮](../performance/17-inplace-dax-seal/docs/RESULTS.md)。历史结果还包括[第 16 轮](RESULTS-p16.md)和[完整基准](RESULTS-baseline.md)。
