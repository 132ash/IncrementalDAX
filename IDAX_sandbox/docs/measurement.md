# P4 测量口径

本文件记录历史 Xarray P4 的口径。早期 E1–E4 仅保留[同栈汇总](../results/paper-eval/paper_eval_summary.csv)。当前 Django 和 Ruff 的口径见[应用评测](../../evaluation/README.md)。

任务是仓库已有 Xarray #6992 的冻结 DeepSeek 工具轨迹，基线提交为 `45c0a114e2b7b27b83c9618bc05b36afac82183c`。主干先完成两段只读调查，再 fork 三条 early 分支；主干完成修复和验证后创建 repository snapshot，再 fork 三条 late 分支。共七条分支路径、最多四个沙箱并发，每组执行 104 条冻结命令。没有调用在线模型、额外安装软件包或扫描工作负载文件来制造缓存共享。

## 时间

- `start_ns` 是已有 OCI/native 基础镜像缓存后的冷 VM 启动到 aenv 返回就绪，不含一次性镜像下载/转换；pool 始终关闭。
- `snapshot_ns` 是原 CLI 的完整 snapshot 调用，包含捕获、父 VM 恢复、repository 发布等。
- `capture-timing.json` 单独记录准备、vCPU/设备暂停和保存。IDAX 准备进一步记录 freeze、seal/root、handoff；GC 关闭，所以 GC 耗时为 0。
- `fork_ns` 是一次请求并行创建三个子沙箱、全部就绪的端到端时间，包含父 VM 捕获和恢复。它不是三个时间的和，也不是单个子 VM 的纯 restore 时间。
- 工具墙钟是各条 shell 命令的 monotonic 时间之和，包含 guest 内等待 I/O 的时间；工具 CPU 来自 `RUSAGE_CHILDREN` 的 user+system。并发分支的墙钟按工具分别累计，不等于实验总历时；aenv 传输与采样开销不计入工具时间。

## 内存

五个观测点为 prefix、early fork ready、early tasks complete、late fork ready、late tasks complete。工具阶段结束后先读取各 guest 的文件 LRU 分类，再经 Firecracker API 暂停所有相关 VM，采集宿主 pagemap。guest census 只读取 `/proc/kpageflags`、`/proc/kcore` 等内核对象，不读取工作负载文件正文；对象偏移用同一 guest 内核配置编译验证。

“物理 PFN 并集”是 **Firecracker 所在 L1 宿主机**上，该组服务 cgroup 内所有进程的 resident PFN，加上相关 rootfs 正文、索引和 RAM 层文件的 resident PFN，按 PFN 去重。文件缓存并集是 guest 普通文件缓存页与 host rootfs 来源正文页的 PFN 并集。IDAX aperture 不属于 guest 普通 RAM，其页由来源正文部分计入；两者重叠时只计一次。

采样器先 mincore，再只触碰已驻留的 backing 页，避免主动读入冷正文；对 sparse 文件的洞不凭文件逻辑大小计内存。OverlayBD 的相对路径按 image config 所在目录解析。实际 native/ublk 存储进程的正文 FD 必须带 O_DIRECT，采样记录保存 FD flags。

该 PFN 口径不含宿主全部内核 slab、EPT 等不可从进程映射枚举的分配，也不是外层物理机的整机 RSS。`cgroup memory.peak` 另行记录该组进程的连续记账峰值，包含其可记账的内核内存；两种数值不能互相替代。阶段 PFN 最大值只能称“采样最大值”。

结果收集发生在分支最后一次内存观测之后；父分支最后收集。原因是 download/sendfile 可以使 IDAX 文件页物化到普通 guest RAM，并短暂 pin 住这些页，改变后续交接和采样状态。

## 一致性与边界

R1 顺序为 OverlayBD→IDAX，R2 为 IDAX→OverlayBD。每组前仅在专用 L1 宿主机执行 sync/drop_caches；两种基础镜像先各自准备一次。物理 CPU 策略固定为 2 GHz，关闭 KSM，两侧共用内核/VMM/tools、virtio-MMIO、balloon/report、dirty tracking、无压缩、O_DIRECT 和 volatile-cache/FLUSH 语义。

各分支最终 `git diff --binary` 在四组之间直接字节比较，全部工具退出状态也逐段逐步比较。调查阶段允许原轨迹中的失败命令；一致回放不等于宣称 Agent 的所有候选修复都通过测试。具体 pytest 摘要另存 `results/task-tests.json`，原始 stdout/stderr 在各分支 `results.tar` 中。

这里只有一个真实仓库任务、每种模式两个样本，不能给出统计显著性或推广到所有 Agent 任务。P1/P3 的完整逐页证明回答共享机制是否生效；P4 回答这个受控任务中的成本与效果。

## M1.5 fork 时间线

Rust `clock_gettime(CLOCK_MONOTONIC)` 与 Python `time.monotonic_ns()` 使用同一 L1 宿主机时钟。父 capture、父 resume/thaw 与三个子分支的 storage、VMM launch、load_snapshot、FD 登记、restore-ready、resume/thaw、envd ready 均保留起止区间。broker 内部还记录 clone/native init、重连尝试的失败阶段与异常类型；VMM 的 restore-ready 返回 hint、VMA 映射和同步 EPT 预填的独立时间、数量及字节预算。

阶段合计使用最后就绪子分支的区间，三子并发耗时不相加；内部子区间不重复计入。为了对应计划六阶段，表中将 VMM launch 与 FD 登记相加，将 load_snapshot 与 restore-ready 相加；真实执行次序是 launch → load → FD → restore-ready → resume/thaw → envd，时间线图保留该次序。API/调度间隙单列余量。计时 JSONL 写入 L1 专用实验盘，实验结束后才复制到外部目录。

观测版、重连 A/B、预填预算 A/B 均使用完整同一轨迹；正式结果仍取两轮交替四组。旧 M1 缺少细分区间，不能将新的阶段数字反填成旧样本的精确分解。M1 原摘要可按[M1 报告](M1-report.md)中的 Git 版本查询。四路实测的当前指标见[当前应用片段验收](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)。
