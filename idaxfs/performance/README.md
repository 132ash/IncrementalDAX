# Incremental DAX 性能与共享性

最新结论见 **[DAX 与 AgentENV OverlayBD 的对照报告](comparison/README.md)**，完整数字见 [对照数据](comparison/RESULTS.md)。

- **文件系统 checkpoint 每轮额外约 80 ms。** 在 32 MiB 设备、16 MiB 映射文件、64 页修改的配置下，成对额外耗时中位数为 **81.5 ms**，主要来自宿主持久索引与事务处理；直接映射管理已降至约 5 ms。
- **共享不可变文件页确实只有一个宿主物理副本。** 四台不同视图的 VM 共访问 16,384 页，对应 4,224 个不同来源页，实测恰好 4,224 个宿主物理页；写入后按实例产生私有副本。
- **冷读取更快，热 `pread` 和 COW 写入更慢。** guest 缓存冷、宿主数据已驻留时，DAX 省去块设备往返；热 `pread` 因逐页状态与映射查询慢约 **18%–33%**。checkpoint 的全文件映射撤销还会带来恢复后的重新缺页成本。

## 目录

| 目录 | 内容 |
| --- | --- |
| [comparison/](comparison/README.md) | 当前三个问题的结论、真实 OverlayBD 对照、物理页验证和运行时访问测试 |
| [comparison/RESULTS.md](comparison/RESULTS.md) | 从原始样本生成的 checkpoint 分解和访问耗时表 |
| [comparison/METHODOLOGY.md](comparison/METHODOLOGY.md) | 比较口径、实验步骤和复现命令 |
| [comparison/results/](comparison/results/README.md) | 当前矩阵、共享性证据、环境和验证日志 |
| [optimization/](optimization/README.md) | 上一轮增量映射、批量绑定、写回与索引读取的优化记录；保留优化前后对照与原始验证 |

`optimization` 保存优化前后的对比，以及约 1 ms 的 OverlayBD 存储后端重放；`comparison` 保存真实 guest/ublk 路径的文件系统 checkpoint 对照、跨 VM 共享和运行时访问结果。
