# 实验脚本

仅保留最终 checkpoint、最近轮正交对比、输入构造及其运行依赖。完整输出写入 `results/`；可提交测量的范围见[数据索引](../data/README.md)。

| 入口 | 用途 |
| --- | --- |
| `checkpoint_final_lab.py`、`demand_fanout_lab.py` | C0/C1/O 最终矩阵，以及 app、读、分支和生命周期的隔离 L1 实验 |
| `checkpoint_results.py`、`checkpoint_regressions.py` | checkpoint 逐轨迹/逐工具轮统计及独立读写回归 |
| `consolidated_report.py`、`startup_acceptance.py`、`memory_results.py` | 最近轮启动、内存、冷/热读、稀疏读和分支的配对统计 |
| `memory_suite.py` | 内存矩阵、消融、观察与长期运行 |
| `checkpoint_fixture_disk.py`、`memory_layout.py`、`memory_fixture.py`、`startup_catalog.py` | 合成输入、文件布局、应用打包盘和离线清单 |
| `sparse_agent_images.py`、`sparse_agent_prepare.py` | 从固定任务定义准备应用镜像 |
| `checkpoint_freeze.py`、`checkpoint_audit.py` | 冻结实现；审计新实验完整输出中的实际源码副本 |

`demand_fanout.py`、`demand_branch.py`、`checkpoint_trajectory.py`、`checkpoint_faults.py`、`checkpoint_write.py` 等负责 L1 内执行；guest、清单、准备控制、内存观察和生命周期模块由这些入口调用。

`native_e1.py`、`native_e2.py`、`native_stages.py`、`sparse_agent.py`、`prepare.py` 等仍提供当前运行器使用的 VM、后端、输入或计时函数，因此保留。C probe 与 guest 模块也是运行依赖。旧池路线及较早 native 的独立运行、报告和诊断入口已删除。

`tests/` 保留当前清单、绑定、恢复、FD、写回、PFN 计量和清理检查；被删除旧入口专用的测试一并移除。底层 VM 和通道实现位于 `benchmarks/support/` 与 `tests/guest/shared/`。

复现：[checkpoint](../../improvement/20261129-checkpoint-latency/TESTING.md) · [启动/内存/读路径](../TESTING.md)。
