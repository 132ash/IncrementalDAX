# 当前实现的关键结果

第 19 轮完成首次私有化合并、连续映射批处理、显式目标池准备和共享后台执行者。最终对照固定 CPU 绑定和 performance 调频模式，基线为 P18 `f5b6a73`。

256 MiB、4 KiB 首次覆盖的三轮中位数：

| 配置 | 准备，ms | 写入，ms | 准备开始至持久确认，ms |
| --- | ---: | ---: | ---: |
| P18 按需 | 0 | 582.26 | 828.77 |
| P19 按需 | 0 | 442.13 | 725.35 |
| P19 大页准备 | 72.31 | 186.00 | 526.04 |
| OverlayBD | 0 | 125.71 | 423.17 |

大页准备加写入比 P18 缩短 55.6%，写入期 KVM 缺页为零。准备增加 256 MiB 池驻留和 15 MiB 描述符及登记记录。与 OverlayBD 剩余约 60 ms 的写入差距集中在首次私有化、PTE 替换和 DAX 索引清理，见[瓶颈分析](../performance/19-write-path/docs/details/BOTTLENECKS.md)。

P19 的 1／4 线程同步写吞吐为 353.47／438.39 MiB/s，fsync P95 为 11.82／38.24 ms；OverlayBD 为 277.89／298.16 MiB/s、14.89／52.00 ms。P19 私有页重复写为 125.67 ms，比 P18 增加 1.7%。

P19 大页准备后的 memory 暂停为 16.02 ms，准备开始至持久确认为 508.71 ms。durable 暂停为 257.15 ms，P18 为 231.48 ms；写入加快后留给后台写回的时间缩短，暂停变化与复测单列在[完整结果](../performance/19-write-path/docs/RESULTS.md)。

Rust 默认及 ublk 测试、60 项 Python、持久化重启与发布中断恢复完成。KCSAN 文件系统压力记录了 Linux 调度器 `_nohz_idle_balance` 的竞争报告，功能检查和 e2fsck 通过，完整状态见[验证记录](../performance/19-write-path/evidence/validation/summary.json)。

[实现与改动](../performance/19-write-path/docs/IMPLEMENTATION.md) · [测试复现](../performance/19-write-path/docs/TESTING.md) · [原始证据](../performance/19-write-path/evidence/README.md)

历史结果见[第 18 轮发布与同步](../performance/18-checkpoint-pipeline/docs/RESULTS.md)、[第 17 轮读写与共享](../performance/17-inplace-dax-seal/docs/RESULTS.md)、[第 16 轮](RESULTS-p16.md)和[完整基准](RESULTS-baseline.md)。
