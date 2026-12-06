# 性能脚本

| 入口 | 用途 |
| --- | --- |
| `core_agent_prepare.py` | 创建测量副本，逐字节验证生产文件并编译核对 guest 页结构偏移 |
| `core_agent_suite.py` | IDAX / OverlayBD，4 / 7 条 rollout，两种顺序配对及独立 I/O 回放 |
| `rl_rollout.py` | 按所选路径执行 GRPO、BPO、并发 TVCache，记录完整保存与 restore |
| `demand_fanout_lab.py` / `demand_fanout.py` | 隔离 L1、固定资源、传递路径数与采集选项 |
| `core_agent_report.py` | 重建完整矩阵，再合并当前与 Round 2 对照的分批汇总 |
| `core_agent_current.py` | 从 Round 3 的 baseline / scoped 原始记录复算指标，校验 24 个样本与终态字节 |
| `agent_io_reconcile.py` | 核对完整压缩 trace 的调用总数，补入已删除临时文件的注记格式 |
| `core_agent_plot.py` | 从 summary.csv 按当前 Canary / 完整矩阵生成分面 PNG / SVG |
| `core_agent_document.py` | 从 CSV 生成可读结果和逐项范围 |
| `agent_cache_observer.py` / `memory.py` | guest 文件页到 host PFN 的映射、去重和总内存观察 |
| `benchmarks/support/agent_cache.py` | guest 普通文件页、目录页和块设备缓冲页分类 |
| `benchmarks/support/agent_io.py` | 普通文件 syscall 及 guest 块设备统计 |
| `lightweight_cpu.py` | 固定 2.8 GHz，记录并恢复 CPU 设置 |

运行命令和指标定义见[实验指南](../TESTING.md)。在 `idaxfs/` 下复算：

```bash
/usr/bin/python3 performance/scripts/core_agent_report.py
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

`experiment_support.py` 提供输入核对和固定实现复制；`lightweight_k1.py`、`lightweight_k2.py`、`lightweight_k3.py` 保留当前机制检查。其余保留模块由运行器、报告或单元测试引用。各测量批次的实现和原始路径记录在 `data/contract.json`，当前快照为 `build/idax-round3/scoped`。

根因诊断与正式性能样本分开运行。先用 `python3 performance/scripts/prepare_perf.py /path/to/perf` 准备实际 perf ELF 及动态库，再给 GRPO 的 `demand_fanout_lab.py` 命令加 `--cpu-profile`：guest 采集控制进程及其工具子进程的 `cpu-clock`，host 采集 VM/后端进程的 `cycles:H`，同时记录 KVM 计数增量。原始函数报告写入 `*-guest-profile.json` 和 `*-host-profile.json`。perf 先写 VM 的 `/run`，避免直接向 9p 输出映射缓冲区。

`--cpu-profile --cpu-counters` 额外采集硬件事件，probe 记录事件可用性和错误。`--read-reuse-probe` 为 Sphinx/Xarray 比较最多 4 MiB 文件的首轮来源缺页与 256 轮热读，字节检查放在计时之外。`--checkpoint-diagnostic` 记录 checkpoint 的 ioctl、来源注册、页替换和函数时间。正常 Canary 用 rusage 测量 CPU，诊断轮次用于函数与事件归因。

`linux/qemu/lightweight-features.json` 的当前阶段策略为：

| 开关 | 默认值 | 行为 |
| --- | --- | --- |
| `handoff_source_only` | `true` | 交接时校验并预读不可变来源，父 VM 的整段来源 EPT 在后续访问建立 |
| `handoff_lazy_windows` | `true` | 通过 `x-idax-window-policy` 暂缓交接期新窗口预填，成功或异常退出后恢复原策略 |
| `window_eager_prefault` | `true` | 运行时新紧凑窗口同步预填 EPT |
| `prefault_profile` | `false` | 独立诊断设为 true，输出逐次来源与窗口时间 |

两个交接开关可分别设为 false 运行对照，使用配套的当前 QEMU 与控制器；子分支 restore 完成热范围准备。实现和量化结果见 [Round 2](../../improvement/IDAX-next/idax_round2_optimization_report.md)、[Round 3](../../improvement/round3/idax_round3_optimization_report.md)。

GRPO 的 `--cpu-profile` 保留 Host `perf -g` 调用栈；它和 BPO 的 `--checkpoint-diagnostic` 在独占 L1 中采集缺页、实际 EPT 叶项变化、失效与 MMIO exit。跨组件时间使用 `CLOCK_MONOTONIC`。GRPO 可用以下命令汇总：

```bash
/usr/bin/python3 performance/scripts/window_profile_report.py RESULTS/agent-replay
```

BPO 的父 VM 交接按 checkpoint 区间读取。来源坐标同时服务短读和大文件 mmap，报告按原来源与紧凑窗口分类；实际映射页数按 present EPT 叶项覆盖计算，`spte_requested` 记录请求级别。原始 trace、调用栈和 probe 状态保存在本地 `results/`。
