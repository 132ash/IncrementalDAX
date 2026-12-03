# 性能脚本

| 入口 | 用途 |
| --- | --- |
| `core_agent_prepare.py` | 创建测量副本，逐字节验证生产文件并编译核对 guest 页结构偏移 |
| `core_agent_suite.py` | IDAX / OverlayBD，4 / 7 条 rollout，两种顺序配对及独立 I/O 回放 |
| `rl_rollout.py` | 按所选路径执行 GRPO、BPO、并发 TVCache，记录完整保存与 restore |
| `demand_fanout_lab.py` / `demand_fanout.py` | 隔离 L1、固定资源、传递路径数与采集选项 |
| `core_agent_report.py` | 读取原始记录，生成指标 CSV、覆盖和字节比较审计 |
| `agent_io_reconcile.py` | 核对完整压缩 trace 的调用总数，补入已删除临时文件的注记格式 |
| `core_agent_plot.py` | 从完整正常样本生成指标比值 PNG / SVG |
| `core_agent_document.py` | 从 CSV 生成可读结果和逐项范围 |
| `agent_cache_observer.py` / `memory.py` | guest 文件页到 host PFN 的映射、去重和总内存观察 |
| `benchmarks/support/agent_cache.py` | guest 普通文件页、目录页和块设备缓冲页分类 |
| `benchmarks/support/agent_io.py` | 普通文件 syscall 及 guest 块设备统计 |
| `lightweight_cpu.py` | 固定 2.8 GHz，记录并恢复 CPU 设置 |

运行命令和指标定义见[实验指南](../TESTING.md)。在 `incremental-dax/` 下复算：

```bash
/usr/bin/python3 performance/scripts/core_agent_report.py
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

`experiment_support.py` 提供输入核对和固定实现复制；`lightweight_k1.py`、`lightweight_k2.py`、`lightweight_k3.py` 保留当前机制检查。其余保留模块由运行器、报告或单元测试引用。历史阶段驱动与旧结果生成脚本已移除。
