# IDAX / OverlayBD 性能数据

结果通过 `series` 关联实现和测量批次：

| series | 实现 | 覆盖 |
| --- | --- | --- |
| `round3-current` | `build/idax-round3/scoped`，当前实现 | 7 条轨迹的 Sphinx/GRPO、Xarray/GRPO、Xarray/BPO；12 个正常样本 |
| `round3-baseline` | `build/idax-round3/baseline`，Round 2 行为 | 相同三组场景；12 个正常样本 |
| `matrix-20261202` | `build/agent-performance/idax` | 18 场景，72 个正常样本、36 个详细 I/O 样本；另有 15 个历史样本 |

每个批次内部按场景、系统和指标分别取两轮中位数。当前三组 Canary 的逐条命令与 168 组终态文件字节检查通过。

## Git 中保留的汇总

| 文件 | 内容 |
| --- | --- |
| [comparison.png](comparison.png) / [SVG](comparison.svg) | 当前三组 Canary 与完整矩阵的分面比值图 |
| [summary.csv](summary.csv) | 按 series / 场景 / 系统 / 指标统计次数、中位数、最小值和最大值 |
| [coverage.csv](coverage.csv) | 各批次场景的正常次数、详细 I/O 次数及指标状态 |
| [contract.json](contract.json) | 当前默认开关、各批次实现、输入、资源、原始路径及指标定义 |
| [机制结果](mechanisms/README.md) | 范围查询、映射窗口、增量共享和多代验证的摘要 |

完整数值与解释见[结果报告](../RESULTS.md)。Git 的数据清单采用白名单；
原始记录和详细表格保留在本地，不进入发布历史。

## 本地生成的明细

| 文件 | 内容 |
| --- | --- |
| `samples.csv` | 完整矩阵的逐次墙钟、CPU、checkpoint、restore、环境和原始路径 |
| `current-samples.csv`、`current-audit.json` | 当前实现与 Round 2 对照的 24 个原始值、来源和逐字节核对 |
| `tools.csv`、`file-io.csv` | 原命令、逐工具耗时、CPU、缺页和 syscall I/O |
| `checkpoints.csv`、`restores.csv` | 逐切点保存分项与逐 child 恢复分项 |
| `memory.csv`、`page-cache.csv`、`cache-boundaries.csv` | 逐次物理内存、缓存分类和观察时点 |
| `io-summary.csv`、`backend-io.csv` | 详细回放与设备 I/O |
| `audit.json`、`mechanisms/*.json` | 命令、终态、验证和机制诊断记录 |

完整矩阵通过 `sample_id` 关联各表；当前样本通过 `series`、场景、系统和 `raw_path` 关联。正式耗时、CPU 和内存
取正常样本，syscall I/O 取完整矩阵的独立详细回放。GRPO 的 checkpoint/restore 为空；Round 3 的 `file_io_status=not_collected` 标识该批次的采集范围。

在 `idaxfs/` 下，完成[实验运行](../TESTING.md)后复算：

```bash
/usr/bin/python3 performance/scripts/core_agent_report.py
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

上述报告脚本读取本地 `results/`，重新生成汇总和详细表格；仅从保留的
`summary.csv` 重绘图表可以单独运行 `core_agent_plot.py`。

保留完整矩阵汇总时，可单独复算当前与 Round 2 对照，再生成文档和图表：

```bash
/usr/bin/python3 performance/scripts/core_agent_current.py --root results/idax-round3
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

`core_agent_current.py` 从 `baseline-*` 与 `scoped-*` 的成功 suite 读取 24 个正常样本，复核冷缓存、PFN、清理、原始命令和终态字节，并更新 `summary.csv`、`coverage.csv` 与 `contract.json`。`core_agent_report.py` 完成完整矩阵复算后调用同一入口。`contract.json` 的 `series` 对象保存各批次独立的实现与来源配置。
