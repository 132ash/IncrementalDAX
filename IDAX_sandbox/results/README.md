# 实验结果索引

- `p0-lab.json`–`p4-lab.json`：各阶段最新正式验收，包含原始 run 位置。P4 同时保存四组独立样本、capture 分解、清理结果。
- `comparison.md`、`comparison.json`、`memory-stages.svg`：两轮原始值、中位数和五阶段内存观测，由 `scripts/summarize.py` 生成。
- `evidence/`：P1/P2/P3 的全部逐页坐标 CSV；`index.json` 对应大体积原始 JSON。
- `task-output/`：七条分支的实际补丁，四组之间直接字节相等；`task-tests.json` 保留 pytest 摘要，`workload.json` 保留轨迹与结果口径。
- `source-identity.json`：同 inode、删除父来源后的子分支字节、EXDEV 拒绝复制。
- `benchmark-host.json`：物理核频率/KSM 的前值、实验设置及恢复结果。
- `versions.json`、`baseline.json`、`guest.config`、`host.config`、`measurement-layout.json`：版本和测量布局依据。
- `validation.json`：最终构建、定向测试、脚本和仓库内容检查。
- `cleanup.json`：最终实验资源和物理宿主机设置恢复检查。

`runs/` 保留全部原始实验、失败调试记录、串口/server 日志和各分支工具输出 tar，不进入 Git。`runs/development-summaries/` 是早期开发模式结果，不能替代 `*-lab.json`。`validation.json` 记录 M1 验收当时的检查范围；发布时使用 `check_git_contents.py --index` 检查暂存内容，并在提交后用 `--all-history` 复查全部提交。

PFN 是 L1 宿主机视角的进程及 backing 并集，不是外层物理机整机内存。只对五个阶段采样，不能称为连续物理峰值；cgroup memory.peak 独立记录。任务中部分 Agent 候选有预期的测试失败，见报告，P4 PASS 不表示所有候选均修复成功。
