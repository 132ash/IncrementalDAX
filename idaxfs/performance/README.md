# 性能实验

目标是用少量实验说明共享收益、普通 IO 成本和 checkpoint 成本。历史结果按实现阶段分别保存；原生写层与恢复见 [11 月 12 日阶段](../improvement/20261112-overlaybd-native/README.md)，当前热缓存与范围映射见 [11 月 20 日结果](../improvement/20261120-native-mapping/RESULTS.md)。

| 入口 | 内容 |
| --- | --- |
| [RESULTS.md](RESULTS.md) | 历史关键结论、读写/同步瓶颈、Agent 工作区结果 |
| [CONFIGURATIONS.md](CONFIGURATIONS.md) | 对照配置、计时边界、物理内存计算 |
| [TESTING.md](TESTING.md) | 四组关键实验及执行命令 |
| [data/](data/README.md) | 逐轮测量、CSV、统计和关键分解 |
| [scripts/](scripts/README.md) | 工作区实验、IO/mmap/生命周期实验、汇总工具 |
| [fixtures/](fixtures/) | 三个历史 Agent 任务的固定修改输入 |

优化阶段的设计和结果统一见 [improvement/history](../improvement/history/README.md)。系统架构、构建和功能验证见 [docs](../docs/README.md)。

原生路线 P1 的独立入口为 `scripts/native_e1.py`；配置、五组配对结果、同步重开与性能分解见 [native P1 结果](../improvement/20261112-overlaybd-native/RESULTS.md)。

P3/P4 入口为 `scripts/native_stages.py`、`scripts/native_vm.py` 和 `scripts/native_report.py`，覆盖原位 checkpoint、四 VM 内存、16 代生命周期、Prettier 和完整 VM 保存/恢复。运行命令见[原生实验手册](../improvement/20261112-overlaybd-native/TESTING.md#p3p4-native-checkpoint-与部署入口)。

热缓存与批量映射入口为 `scripts/native_mapping.py`；`scripts/native_mapping_lab.py` 在独立的 KVM 宿主 VM 中固定文件 THP 与 KVM 配置，运行 E1–E4、三组交替配对和大页策略开关对照。配置、逐次时间、机制 trace 与内存分解见 [20261120 映射阶段](../improvement/20261120-native-mapping/RESULTS.md)。
