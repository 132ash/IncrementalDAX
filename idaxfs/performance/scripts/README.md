# Agent 对比脚本

从 `incremental-dax/` 执行，具体步骤见[TESTING](../TESTING.md)。默认比较当前 IDAX 和 OverlayBD，3 个任务、1/4 VM、5 轮计时与 3 轮内存观测。

```bash
python3 performance/scripts/run.py --dry-run
python3 performance/scripts/run.py --output performance/results/agent-files-20261110
python3 performance/scripts/report.py performance/results/agent-files-20261110
```

| 文件 | 职责 |
| --- | --- |
| `workloads.py` | 完整源码上的浏览、原编辑和复现输入命令 |
| `prepare.py` | 导出任务提交、制作两边共用镜像、生成字节参考 |
| `run.py` | 预览、构建检查、配对顺序、环境保存恢复和运行目录清理 |
| `session.py` | 当前 IDAX/OverlayBD VM、两次 checkpoint、生产者退出后的独立读回 |
| `guest.py` | 相同文件命令计时、checkpoint 握手和内容验收 |
| `memory.py` | QEMU/后端 PSS、宿主缓存和物理页去重；由运行器以 sudo 调用 |
| `report.py` | 覆盖和清理验收、组级统计、配对差、Markdown/CSV |
| `cleanup.py` | 旧测试残留的定向归档清理；默认只预览 |
| `tests/` | 计划覆盖、配对统计和内存去重的单元测试 |

`prepare.py` 可单独生成输入：`--app sphinx --source build/agent-sources/sphinx --output runtime/runs/source-fixture`。正式运行器自动完成该步骤并清理输入盘。

## 输出

```text
results/<批次>/
  plan.json, builds.json, environment-*.json
  inputs/<任务>/                 命令、编辑脚本、内容参考
  samples/<任务>-<VM数>-<模式>-<轮次>-<系统>/
    summary.json, cleanup.json, records.json
    records.tar.xz               控制消息、guest/后端日志和描述
    memory-*.json                仅内存观测轮
  summary.json, analysis.json, samples.csv, RESULTS.md
  runtime-cleanup.json
```

每个工作区的命令和 checkpoint 明细先保留，再按组汇总。进程仍在使用运行目录时，清理保留目录并报错。旧 `benchmarks/` 为已有底层工具、回归测试和历史微基准服务；本轮入口全部在这里。
