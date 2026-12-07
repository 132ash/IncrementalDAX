# IDAX 研究动机实验

本目录通过真实代码任务的固定命令轨迹，比较独立 VM 中块设备与共享文件层的
执行、保存恢复和内存成本。文件系统实现位于 [idaxfs](../idaxfs/README.md)。

| 实验 | 目的 |
| --- | --- |
| [单任务回放](experiments/exp1-single-app-smoke/README.md) | Prettier #14400，验证相同轨迹的执行与正确性 |
| [多轮保存恢复](experiments/exp2-multi-rounds/README.md) | Prettier #6604，观察四轮 checkpoint 后的访问 |
| [多分支轨迹](experiments/exp3-RL-fork/README.md) | Prettier、Xarray、Sphinx，在不同调度中观察共享 |

`experiments/` 保存运行器、固定输入和分析脚本；`results/` 保存结果。
Git 保留结果 Markdown 摘要，原始 trace、逐次表格和日志留在本地。

从项目根目录查看统一入口：

```bash
bash moti/experiments/run.sh --help
```

[实验入口](experiments/README.md) · [结果摘要](results/README.md) ·
[研究动机文档](../docs/design/01-motivation.md) · [构建与部署](../docs/implementation/03-build-and-environment.md)
