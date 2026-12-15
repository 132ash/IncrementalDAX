# 历史 Firecracker 实验

当前三任务的配对回放见[四路结果](../../docs/evaluation/results/FAIR-RESULTS.md)。本目录保留早期嵌套环境的摘要、逐页证据和图表，原始运行目录已清理。JSON 和 CSV 中的 run 路径是当时的记录。

- [E1–E4](paper-eval/README.md)包括[执行清单](paper-eval/experiment_checklist.csv)、[报告](paper-eval/paper_eval_report.md)和[轮次 CSV](paper-eval/paper_eval_summary.csv)。当时的 E3 只评估了镜像缓存 GC，后续原生来源回收和合并见[历史阶段结果](../../docs/design/07-evaluation-results.md)。
- 本目录根部保存 [M1.5 对照](comparison.md)。[M1 报告](../docs/M1-report.md)说明如何查看更早的摘要。

## M1.5 文件说明

- `p0-lab.json`–`p4-lab.json`：各阶段最新正式验收，包含原始 run 位置。P4 同时保存四组独立样本、capture 分解、清理结果。
- `comparison.md`、`comparison.json`、`memory-stages.svg`：两轮原始值、中位数和五阶段内存观测，由 `scripts/summarize.py` 生成。
- `evidence/`：P1/P2/P3 的全部逐页坐标 CSV；`index.json` 对应大体积原始 JSON。
- `task-output/`：七条分支的实际补丁，四组之间直接字节相等；`task-tests.json` 保留 pytest 摘要，`workload.json` 保留轨迹与结果口径。
- `source-identity.json`：同 inode、删除父来源后的子分支字节、EXDEV 拒绝复制。
- `benchmark-host.json`：物理核频率/KSM 的前值、实验设置及恢复结果。
- `versions.json`、`baseline.json`、`guest.config`、`host.config`、`measurement-layout.json`：版本和测量布局依据。
- `validation.json`：最终构建、定向测试、脚本和仓库内容检查。
- `cleanup.json`：最终实验资源和物理宿主机设置恢复检查。

PFN 是 L1 宿主机视角的进程及 backing 并集，不是外层物理机整机内存。只对五个阶段采样，不能称为连续物理峰值；cgroup memory.peak 独立记录。任务中部分 Agent 候选有预期的测试失败，见报告，P4 PASS 不表示所有候选均修复成功。
