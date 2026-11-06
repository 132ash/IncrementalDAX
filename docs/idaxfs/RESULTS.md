# 当前实现的关键结果

第 17 轮完成 KVM 封存映射保留、pwrite/mmap 的共享别名更新，以及 ext4/JBD2 一致内存切分与后台保存。原地封存保留 P，下一代修改进入 Q；memory 与 durable 分别返回内存完成和持久完成确认。

256 MiB 工作集、每项三轮的暂停中位数如下，单位 ms：

| 场景 | IDAX durable | IDAX memory | OverlayBD durable |
| --- | ---: | ---: | ---: |
| mmap prepared | 36.89 | — | 28.12 |
| mmap immediate | 806.37 | 185.92 | 810.53 |
| pwrite immediate | 980.85 | 182.81 | 767.24 |

memory 的最终持久化约 1.6 秒。24 个有效 checkpoint 样本均通过独立 OverlayBD 内容读回和 e2fsck。普通 I/O 初测 11/16 项达到目标，两项 4 KiB 读在复测中达到目标；同步写、单线程混合访问及部分 durable 指标仍有差距。整机首次读跟踪还记录到 13 个池页 KVM 缺页，应用 PFN 全部保留。配对复测与完整数值见[本轮结果](../performance/17-inplace-dax-seal/docs/RESULTS.md)。

256 MiB 双消费者在生产 VM 退出后共享全部 65,536 个宿主页；各自覆盖 4 MiB 后，各有 1,024 个私有页，剩余 64,512 页继续共享。Rust 70 项、Python 50 项，以及 basic/KASAN/KCSAN、固定压力轨迹、同步依赖和四个故障边界均通过。

[实现与改动](../performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md) · [完整测量](../performance/17-inplace-dax-seal/docs/details/MEASUREMENTS.md) · [阶段验证](../performance/17-inplace-dax-seal/docs/details/VALIDATION.md) · [证据](../performance/17-inplace-dax-seal/evidence/README.md)

历史结果保存在[第 17 轮起点](../performance/17-inplace-dax-seal/docs/BASELINE.md)、[第 16 轮](RESULTS-p16.md)和[完整基准](RESULTS-baseline.md)。
