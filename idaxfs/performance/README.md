# Incremental DAX 性能与共享性

最新结论见 **[DAX 与 AgentENV OverlayBD 的对照报告](comparison/README.md)**，完整数字见 [对照数据](comparison/RESULTS.md)。

- **checkpoint 有额外成本。** 在相同文件系统快照口径下，32 MiB 设备、16 MiB 映射文件、64 页修改时，DAX 相比真实 OverlayBD guest 路径每轮额外约 **81.5 ms**。完整 AgentENV VM checkpoint 还包含 RAM 快照，当前没有测得其净差值。
- **共享不可变文件页确实只有一个宿主物理副本。** 四台不同视图的 VM 共访问 16,384 页，对应 4,224 个不同来源页，实测恰好 4,224 个宿主物理页；写入后按实例产生私有副本。
- **运行时速度取决于访问方式。** guest 缓存冷、宿主数据已驻留时，DAX 的 `pread` 明显更快；热 `pread` 在本机反而慢约 18%–33%。首次 mmap 和 checkpoint 后重新缺页也有额外成本，不能笼统地说 DAX 总是更快。

## 目录

| 目录 | 内容 |
| --- | --- |
| [comparison/](comparison/README.md) | 当前三个问题的结论、真实 OverlayBD 对照、物理页验证和运行时访问测试 |
| [comparison/RESULTS.md](comparison/RESULTS.md) | 从原始样本生成的 checkpoint 分解和访问耗时表 |
| [comparison/METHODOLOGY.md](comparison/METHODOLOGY.md) | 比较口径、实验步骤和复现命令 |
| [comparison/results/](comparison/results/README.md) | 当前矩阵、共享性证据、环境和验证日志 |
| [optimization/](optimization/README.md) | 上一轮增量映射、批量绑定、写回与索引读取的优化记录；保留优化前后对照与原始验证 |

两类实验分开保存：`optimization` 回答“这些优化改善多少”，`comparison` 回答“现在与 OverlayBD 比怎样”。前者约 1 ms 的 OverlayBD 存储后端重放不包含 guest/ublk，不能与当前完整文件系统操作直接相减。
