# 论文评估补跑

评估问题与要求见[原计划](../docs/idax_firecracker_paper_eval_plan.md)。本批次采用 M1.5 默认恢复策略，按 E1 → E2 → E3 → E4 串行执行；数据随本批次归档。原始运行目录已清理，历史回执中的路径只用于识别当时的样本。重新生成详细报告和运行完整验收需要新一轮原始输出。

| 实验 | 配置清单 | 重复次数 | 核验 |
| --- | --- | --- | --- |
| E1 | Xarray #6992、Sphinx #7590、Prettier #6604；OverlayBD / IDAX；4 并发、7 分支 | 每侧 3 轮，顺序 O→I / I→O / O→I | 补丁字节、退出码、pytest/Jest 计数、O_DIRECT FD、清理 |
| E2 | Xarray；1 / 4 / 7 并发；OverlayBD / IDAX | 每侧 2 轮，交替顺序 | 同一调查前缀后，每个 VM 完整执行主干剩余命令；逐配置比较输出 |
| E3 | Xarray 基础镜像；GC off / on；6 代；每代写 32 MiB，fork 2 子后保留 1 子 | 每侧 2 轮，交替顺序 | 每代新增热点页 PFN / 字节、磁盘块数、回收记录、清理 |
| E4 | Xarray 主干前四段 + 32 MiB 新增热点文件；完整机制 / zeroed off / handoff off | 每配置 2 轮，反向顺序 | RAM 导出体积、保存时延、3 子文件 PFN、完整文件字节和补丁 |

E2 使用相同的每 VM 工作量，独立于 E1 的异构七分支图。E3 的 snapshot 指 fork 内部的捕获阶段，另列整个 fork 就绪时间；GC 是已有 AgentENV image-cache collector，不等同于新增生产级原生来源回收器。E4 的新增文件是机制微实验输入，不混入 E1/E2 的真实工具轨迹。

[配置执行清单](experiment_checklist.csv) 和 [逐项覆盖清单](coverage_checklist.csv) 分别记录实验是否通过及结论的适用范围。最大密度、native 历史来源回收、缺少数据的 Round 4 不因配置执行通过而视为已验证。

交付文件：

- [评估报告](paper_eval_report.md)：原始轮次、中位数、结论及限制；`e1.svg`、`e1-costs.svg`、`e2.svg`、`e3.svg`、`e4.svg` 为可编辑矢量图。
- [汇总 CSV](paper_eval_summary.csv)：`row_type=run` 表示一组独立运行，`row_type=generation` 表示 E3 链内的一代，两者不能合并计作独立重复。`raw` 相对于 `IDAX_sandbox/`；空单元格表示该实验不采集此项。
- [statistics.json](statistics.json)、[scaling.csv](scaling.csv)、[memory_stages.csv](memory_stages.csv)：统计量、边际内存和各采样阶段；误差范围均为 min/max，不是置信区间。
- [逐组验收](run_checklist.csv)、[最终验证](validation.json)、[清理记录](cleanup.json)、[环境](environment.json)：控制变量与验收证据。`task-output/` 保存各真实任务七条分支的补丁。
- `evidence/e3/` 和 `evidence/e4/`：每子、每页的 GPA、host PFN 和来源 inode/offset。完整逐页 JSON、命令输出及 GC 日志只在运行时生成。

从仓库根目录执行：

先满足 [M1 运行前提](../../docs/runbook.md)，包括已经构建的内核/VMM/tools、三个本地 ext4 fixture，以及 `prepare-registry.sh` 创建的本地 registry。基础镜像输入只读导入，冻结轨迹不被改写。

```bash
python3 IDAX_sandbox/scripts/paper_eval/prepare.py
source IDAX_sandbox/scripts/env.sh
python3 IDAX_sandbox/scripts/apply-agentenv.py
cargo build --release --locked --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server
python3 IDAX_sandbox/scripts/paper_eval/run.py
python3 IDAX_sandbox/scripts/paper_eval/report.py
docker stop idax-m1-registry
python3 IDAX_sandbox/scripts/paper_eval/validate.py
```

`run.py --only E1|E2|E3|E4` 可选择一个阶段；默认跳过已经通过的配置，`--force` 保留旧 raw run 并重新测量。不得同时启动两个实例。`benchmark.py` 负责物理 CPU/KSM 的设置与恢复。原始日志位于每个配置下的 `results/runs/`，被 Git 忽略。`p4-lab.json` 是轻量摘要；全部逐命令结果保留在它指向的原始 run 中。

内存积分使用 50 ms 的 `cgroup memory.current` 梯形积分，从调用 start 到最终任务阶段内存观测结束，包含轨迹安装、PFN 采样、early 分支结果收集与退役；不含最后阶段的下载与销毁。它是测量流程的积分，不是仅工具执行区间的积分。PFN 仍是阶段采样最大值，不是连续峰值。

首次 Xarray 六组在退出码门禁处发现 `cat … | head` 的 SIGPIPE 竞态：一个只读探测返回 141，其余返回 0，stdout/stderr 逐字节相同。该批全部排除并保留于 [excluded_preflight.json](excluded_preflight.json) 和 [原始数值](excluded_preflight.csv)。论文回放通过 `IDAX_REPLAY_DRAIN_HEAD=1` 让管道中的 `head` 输出指定前缀后消费剩余管道数据，保持原命令文本、pipefail 和实际退出码；生产者或读取器的真实失败仍传播。两侧一致应用后整批重跑，不混入旧批样本。该适配会消费原命令已经请求的其余输出，应区别于 M1.5 的原回放口径；默认 M1 回放不启用此策略。

实验开关默认为既有行为：`IDAX_RAM_ZEROED=on`、`IDAX_CAPTURE_HANDOFF=on`、`IDAX_IMAGE_GC=off`。GC on 使用 1 秒维护周期；`IDAX_GC_TRACE` 仅记录已有回收器的真实结果。zeroed off 将已判定为零的范围按普通 RAM 写出，仍保留覆盖语义，不能用省略这些范围来伪造消融。

E3 的 `final_gc_unreclaimed_candidates=0` 由连续两次完整扫描 `collected=0` 且无 `unverifiable` / `delete_failed` 推出；它不是 native GC 队列计数。每次扫描的保留原因另存。既有 capture 计时器的 `gc_enabled:false` 是旧版固定字段，E3 的实际开关以 run 级 `gc_enabled` 和 `gc.jsonl` 记录为准，不能用该旧字段判断回收器是否运行。
