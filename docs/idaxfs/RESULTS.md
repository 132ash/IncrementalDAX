# 当前实现的关键结果

第 20 轮完成待用页引用、候选登记直接激活、DAX 索引原位转换及批量 TLB 刷新。按 0、A、B、C、D、E 顺序实施并逐阶段验证，基线为 P19 `c8752fe`。

固定 CPU 绑定和 performance 调频，256 MiB 文件执行 4 KiB 顺序 pwrite。准备后首次写各三轮交替测量，重复写及 OverlayBD 各一轮：

| 条件 | 准备，ms | 写入，ms | durable 暂停，ms |
| --- | ---: | ---: | ---: |
| P19 准备后首次写 | 71.83 | 184.41 | 261.14 |
| P20 准备后首次写 | 75.47 | 178.18 | 267.28 |
| P19 私有页重复写 | 0 | 125.89 | 109.85 |
| P20 私有页重复写 | 0 | 122.12 | 111.89 |
| OverlayBD 预读后首次写 | 0 | 126.90 | 279.57 |

首次写缩短 3.4%，相对同版本重复写的附加耗时缩短 4.2%，写入期 KVM 缺页为零。准备后转换路径的动态分配、旧内容复制、索引删除及重建均为零。64 KiB 定向诊断中，TLB 刷新事件从 65,752 降至 4,313 次。

新增准备元数据为 1.5 MiB，池驻留保持 256 MiB。准备加写入从 255.97 ms 降至 253.65 ms；durable 暂停增加 2.4%，准备至持久确认从 527.44 ms 增至 533.02 ms。旧代 detach 新增索引清理，耗时从 0.02 ms 增至 3.17 ms。分项和范围见[完整结果](../performance/20-write-transition/docs/RESULTS.md)。

basic、KASAN、KCSAN 的关键转换、并发、故障注入、两代封存及持久化重启通过；basic 文件系统压力、普通 DAX、大页定向回退和 60 项 Python 单元测试通过。最终诊断内核用例的内存访问及并发报告均为空。

[实现与改动](../performance/20-write-transition/docs/IMPLEMENTATION.md) · [测试复现](../performance/20-write-transition/docs/TESTING.md) · [原始证据](../performance/20-write-transition/evidence/README.md)

历史结果：[第 19 轮写入路径](../performance/19-write-path/docs/RESULTS.md) · [第 18 轮发布与同步](../performance/18-checkpoint-pipeline/docs/RESULTS.md) · [第 17 轮读写与共享](../performance/17-inplace-dax-seal/docs/RESULTS.md) · [第 16 轮](RESULTS-p16.md) · [完整基准](RESULTS-baseline.md)。
