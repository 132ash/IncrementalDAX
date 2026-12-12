# AgentSandboxBench

在真实沙箱内重放[统一任务库](../workloads/README.md)的冻结事件，比较内存、I/O 和工具耗时。[当前入口与示例](../rollout/README.md)默认运行原版 AgentENV（A）和完整 IDAX（C）。保留原版服务、仅替换 guest 内核的 B 暂缓测试。

本目录还保留早期固定任务的兼容入口。原始范围见 [M1–M6 交付记录](docs/adapt/EVALUATION_PLATFORM_STATUS.md)和[精简验收记录](docs/adapt/CONSOLIDATION_STATUS.md)。

## 先跑离线检查

在已安装 Bash、Python 3.12 及 [Python 依赖](requirements-release.txt) 的 Linux 主机上执行：

```bash
bash scripts/check-platform-offline.sh
```

看到 `status=PASS scope=platform-offline` 表示平台离线用例通过。此命令不拉镜像、不启动沙箱。实跑另需本地固定镜像、冻结输入、参考结果和已准备的后端服务，见[协作者指南](docs/COLLABORATOR_GUIDE.md)。

```text
scripts/       任务入口、调度、宿主与 guest 采集器
configs/       固定任务与调度配置；workloads/ 为统一 registry
tests/         离线平台测试及两份轻量固定文件清单
patches/       AgentENV 测量补丁与可选诊断内核移植参考
third_party/   上游许可证
docs/          指标定义、结果摘要及少数运行时依赖
```

早期 14 项固定任务的输入、运行入口和核心模块见[协作者指南](docs/COLLABORATOR_GUIDE.md)，历史基线与预期非零退出说明见[外部任务摘要](docs/EXTERNAL_WORKLOADS_SUMMARY.md)。

## 历史计划和实测

- [仓库整合与精简计划](docs/adapt/REPO_CONSOLIDATION_AND_PRUNING_PLAN.md)
- [内核升级手册](docs/adapt/KERNEL_UPGRADE_RUNBOOK.md)与[本机验收及长期默认记录](docs/adapt/KERNEL_BUILD_STATUS.md)
- [Evaluation 平台计划](docs/adapt/NEXT_EVALUATION_PLATFORM_PLAN.md)与[M1–M6 交付记录及运行指南](docs/adapt/EVALUATION_PLATFORM_STATUS.md)

Guest 与 Host 的 `6.19.9` 内核已经独立构建并完成虚拟机冒烟；物理机已启动 `6.19.9-idax-asb-host`，通过 A.4 和实际 Guest 启动复验，并在 A.5 设为长期默认，旧 `6.19.9+` 完整保留供手动回退。`configs/kernel-profile.json` 记录产物、能力和验收证据；新的 Guest B-Core 支持 DAMON，不提供旧 Guest PFN 诊断路径要求的 `/proc/asb_pagecache`。

## 核心结果速览

| 问题 | 实测结果 | 阅读 |
|---|---|---|
| 能否在一秒内核对七支的缓存物理页？ | 同一快照连续五批，派发到去重结果可用中位 924.777 ms；最慢批余 40.747 ms，不含挂载探针。 | [测量结果](docs/MEASUREMENT_SUMMARY.md) |
| 工具运行时能否区分宿主驻留与 guest 缓存？ | Prettier GRPO 有 189/189 个动作后核对点。同次分解中，约 99.8% 的动作点宿主 PSS 峰值来自 Guest RAM；guest 自己的已用峰值中约六成是缓存与缓冲区。 | [指标口径](docs/HOST_PHYSICAL_METRICS.md) |
| 推理空窗是否值得还页？ | 七沙箱 TVcache、每窗 4 秒：两任务各三轮，规整相对等时等待均降低 PSS 峰值、加权均值与积分。原生 DAMON 水位不是文件缓存上限。 | [缓存控制结果](docs/PAGE_CACHE_CONTROL_SUMMARY.md) |

完整的**已提交**历史在 `archive/research-log-202612`（`dc93a79`），可用 `git ls-tree archive/research-log-202612 docs/records/` 查看。后续研究分支和原实验主机上的未跟踪记录不在该归档快照中；结果摘要注明了各自来源。
