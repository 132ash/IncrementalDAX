# 实验结果索引

论文补跑集中在 [paper-eval/](paper-eval/README.md)：[E1–E4 完整清单](paper-eval/experiment_checklist.csv)、[评估报告](paper-eval/paper_eval_report.md)、[原始轮次汇总 CSV](paper-eval/paper_eval_summary.csv)。包含三仓库主矩阵、1/4/7 并发、多代 GC 和两项 Firecracker 消融；每个配置保留独立原始 run 指针。以下根目录文件继续保存 M1.5 的历史验收，避免混用不同实验口径。

E3 当前仅覆盖镜像缓存 GC，Firecracker 尚未接入 native BlockGC；执行通过不代表活链空间收敛。其余边界和缺少原始数据的历史消融见[逐项覆盖与缺口](paper-eval/coverage_checklist.csv)。

本目录根部为 **M1.5 结果归档**；P3/P4、对照图表、逐页 P3 证据和验证/清理记录对应 M1.5。完整结论见 [M1.5 报告](../improvements/M1.5_fork/experiment/report.md)，观测版、两个 A/B 和正式实验各自保存在[独立目录](../improvements/M1.5_fork/experiment/README.md)，[M1 原始摘要](../improvements/M1.5_fork/experiment/results/m1-baseline/)另存。

- `p0-lab.json`–`p4-lab.json`：各阶段最新正式验收，包含原始 run 位置。P4 同时保存四组独立样本、capture 分解、清理结果。
- `comparison.md`、`comparison.json`、`memory-stages.svg`：两轮原始值、中位数和五阶段内存观测，由 `scripts/summarize.py` 生成。
- `evidence/`：P1/P2/P3 的全部逐页坐标 CSV；`index.json` 对应大体积原始 JSON。
- `task-output/`：七条分支的实际补丁，四组之间直接字节相等；`task-tests.json` 保留 pytest 摘要，`workload.json` 保留轨迹与结果口径。
- `source-identity.json`：同 inode、删除父来源后的子分支字节、EXDEV 拒绝复制。
- `benchmark-host.json`：物理核频率/KSM 的前值、实验设置及恢复结果。
- `versions.json`、`baseline.json`、`guest.config`、`host.config`、`measurement-layout.json`：版本和测量布局依据。
- `validation.json`：最终构建、定向测试、脚本和仓库内容检查。
- `cleanup.json`：最终实验资源和物理宿主机设置恢复检查。

`runs/` 保留 M1 原始实验，M1.5 原始实验在 `improvements/M1.5_fork/experiment/results/*/runs/`；均不进入 Git，最新路径以 `*-lab.json` 为准。`runs/development-summaries/` 是早期开发模式结果，不能替代正式验收。`validation.json` 明确记录 M1.5 新跑的检查和继承的未改动 M1 P0/P1/P2、durable FLUSH/FUA 证据；发布时使用 `check_git_contents.py --index` 检查暂存内容，并在提交后用 `--all-history` 复查全部提交。

PFN 是 L1 宿主机视角的进程及 backing 并集，不是外层物理机整机内存。只对五个阶段采样，不能称为连续物理峰值；cgroup memory.peak 独立记录。任务中部分 Agent 候选有预期的测试失败，见报告，P4 PASS 不表示所有候选均修复成功。
