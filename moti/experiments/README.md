# 实验脚本

每个实验包含 `workloads/`（固定任务输入）和 `systems/{agentenv,trenvx}/`（系统适配）；`lib/` 提供 host cgroup、VMM PSS 和内存映射采集器。部署要求见 [docs/deployment](../../moti/experiments/environment.md)。所有命令从仓库根目录执行。

## 可用实验

| 实验 | 规模与生命周期 | 运行入口 |
| --- | --- | --- |
| [Exp1](exp1-single-app-smoke/README.md) | 26 个动作；单实例 | 公共 `run.sh` |
| [Exp2](exp2-multi-rounds/README.md) | 4 轮 × 8 个动作；每轮保存并恢复 | 公共 `run.sh` |
| [Exp3](exp3-RL-fork/README.md) | 3 个任务；每任务 7 条轨迹；GRPO/BPO/TVCache | 实验内 `systems/*/run.sh` |

```bash
# Exp1
bash moti/experiments/run.sh agentenv prettier-14400
conda activate hybridfs
bash moti/experiments/run.sh trenvx prettier-14400 setup
bash moti/experiments/run.sh trenvx prettier-14400

# Exp2
bash moti/experiments/run.sh agentenv-page-cache prettier-6604
bash moti/experiments/run.sh agentenv-drop-cache prettier-6604
bash moti/experiments/run.sh trenvx prettier-6604 setup
bash moti/experiments/run.sh trenvx prettier-6604
python3 moti/experiments/exp2-multi-rounds/compare.py
```

Exp3 必须同时选择任务镜像、模板和结果目录，完整命令见[多分支测试流程](../../moti/experiments/environment.md)。首次运行 TrEnv-X 执行 `setup`；已有同名模板时脚本拒绝覆盖。只有有意重建时才使用 `REBUILD_TEMPLATE=1`。

## 入口与目录解析

公共 `run.sh` 对应当前三个实验目录。Prettier 的 Exp3 可用
`bash moti/experiments/run.sh agentenv prettier-6604-rl-fork bpo`；
Xarray、Sphinx 按部署文档设置任务镜像和模板后使用实验内入口。
在 `run.sh` 后添加 `--dry-run` 可以检查路由，命令只打印目标脚本路径。

Exp3 默认输出位于 `moti/results/exp3-RL-fork/`。多任务比较显式设置
`OUTPUT_ROOT`，按任务、系统与策略分开归档。`/var/lib/trenvx-exp5-cow`、
cgroup、guest 路径和已创建模板的名称继续与本地运行环境对应。

## 输入、输出与测量

- Exp1/2 的动作位于 `actions/*.sh`；manifest 固定顺序和哈希。Exp3 用 `rollouts.json` 表示轨迹图，用 `segments/*/actions.tsv` 保存实际命令，[公共校验器](exp3-RL-fork/frozen_trace.py)检查冻结输入。
- 输出使用独立 `raw/<run-id>/`；`RUN_ID` 可显式指定，已有目录会被拒绝覆盖。Exp3 按 `<task>/<system>/<scenario>` 归档。
- 工具时间只覆盖动作本身；生命周期时间单独记录。guest `Cached`、host cgroup `file`、VMM PSS 和 DAX 映射容量含义不同，不得混加。
- 分析器会重写所属结果目录的 `summary.md`、图表或派生表；raw 保持逐次归档。当前 checkout 未包含被 Git 忽略的 raw，重建已有报告前需从实验机补齐。验收标准见[部署与测试](../../moti/experiments/environment.md)。
