# 关键结果

2026-11-03，第 12 轮。后台写回、文件范围 fsync、增量子树租约和事件控制已实现；多线程优势与跨 VM 缓存节省保留。**fsync、checkpoint 和首次访问仍未达到计划目标，严格 KCSAN 检查仍为 FAIL。**

[实现、方法与限制](../performance/12-checkpoint-fsync/RESULTS.md) · [全部配对表格](../performance/12-checkpoint-fsync/TABLES.md) · [压缩证据与重建方法](../performance/12-checkpoint-fsync/evidence/README.md) · [优化前基线](RESULTS-baseline.md)

对照为 AgentENV（FLUSH 修复），数值按 **IDAX / AgentENV** 排列。读写、短 checkpoint、持续/突发轨迹均做三组配对；应用、内存和消融各一组。中位数先在运行内计算，再跨运行计算；p95、最大值和运行间范围见完整表格。

| 指标 | 最终结果 |
| --- | --- |
| 16 线程 64 KiB 共享热读 | 1.796 / 0.908 Mops/s，**1.98×** |
| 16 线程多文件 4 KiB 随机写 | 10.756 / 5.228 Mops/s，**2.06×** |
| 单线程 4 KiB 读写、混合 | 吞吐为对照的 0.85～0.90×，未整体达到 90% 目标 |
| 1 / 16 线程 fsync p50 | 38.76 / 14.96 ms；538.58 / 214.11 ms |
| 64 页变化的 checkpoint 暂停 | 57.91 / 14.60 ms；汇总 p95 为 2,253.70 / 1,566.27 ms |
| 持续 / 突发更新的暂停 | 546.65 / 150.80 ms；532.77 / 106.93 ms |
| 持续更新后完整 256 MiB 首次遍历 | 约 62 / 1.36 ms；第二遍约 0.76 / 1.13 ms |
| Prettier 四轮命令＋checkpoint | **19.709 / 7.373 s**；32 条命令及快照验证均通过 |
| 四 VM 共享唯一缓存 | 64.50 / 320.91 MiB，节省 **79.9%** |
| 各 VM 私有写 4 MiB 后唯一缓存 | 96.56 / 336.98 MiB，节省 **71.3%** |
| 64 MiB 首次冷读 | 575.21 / 899.58 MiB/s，0.64× |

持续更新中，后台写回把暂停前脏页中位数降到 34～72 页，采样最老脏页最大 169 ms；关闭后台的一组分别为 7,954 页和 7,741 ms。后台在第一个 checkpoint 前已持续完成写入，但宿主交接仍占较多暂停，且更频繁写回减少了重复修改合并的机会。详细来源计数、吞吐和[曲线](../performance/12-checkpoint-fsync/writeback.svg)一并保留。

小变化暂停相较旧记录的 262.65 ms 降低，但两种系统都换用了事件控制，不能将其全部归于存储算法。固定修改 64 页的租约测试中，256 MiB / 1 GiB 视图分别访问 183 / 185 个节点、各新开一个层。可选 64 页预热把诊断映射首次遍历降至 0.143 ms，但总成本未证明有稳定收益，默认关闭。

短 checkpoint 和 Prettier 的秒级异常全部纳入结果。分项显示 guest 刷写/冻结和宿主持久化等待增长；宿主存储监控启动晚于这些异常，原因尚未完整归属，不能剔除样本或归咎于外部负载。

Rust 62 项、Python 30 项及 basic/KASAN/KCSAN 功能、共享、恢复、回收、旧页引用和写回故障用例通过。KCSAN 共 14 条报告，8 条匹配同内核原生 ext4 访问位置，**6 条未匹配**（时间戳、inode bitmap 和 ext4 分配器）；严格分类检查返回非零。见[验收摘要](../performance/12-checkpoint-fsync/evidence/validation.json)与[完整定位](../performance/12-checkpoint-fsync/RESULTS.md#正确性与-kcsan)。
