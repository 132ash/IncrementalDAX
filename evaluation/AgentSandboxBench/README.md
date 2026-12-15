# AgentSandboxBench

AgentSandboxBench 提供 VM 管理、宿主监控和结果导出。按[三任务步骤](../README.md)用[统一任务库](../workloads/README.md)采集轨迹后，按[公平性协议](../ablation/FAIR.md)在 A、A-drop、S 和 C 上回放冻结图。

| 用途 | 入口 |
| --- | --- |
| 规划和回放冻结的轨迹 | [run_evaluation_matrix.py](scripts/run_evaluation_matrix.py) 的 `--campaign` 或 `--cluster-mix`。默认只生成计划，增加 `--execute` 后启动服务 |
| 准备镜像、管理 VM 与核验清理 | [镜像准备命令](../rollout/prepare_images.py) · [运行环境](scripts/evaluation_runtime.py) |
| 统计 CPU、内存和 I/O，导出配对结果 | [宿主监控](scripts/host_sandbox_monitor.py) · [导出脚本](scripts/export_paper_artifacts.py) |

## 离线检查

从仓库根目录执行。依赖见[离线环境说明](../rollout/README.md#先在无密钥环境检查)和[绘图环境版本](requirements-release.txt)。

```bash
bash evaluation/AgentSandboxBench/scripts/check-platform-offline.sh
```

看到 `status=PASS scope=platform-offline` 表示静态检查和离线测试通过。此命令不拉镜像、不启动沙箱。

## 历史实验

[协作者指南](docs/COLLABORATOR_GUIDE.md)保留固定任务入口、模块索引和内核验收记录。[外部任务摘要](docs/EXTERNAL_WORKLOADS_SUMMARY.md)说明历史基线与预期非零退出。下表来自早期专项实验，当前四组数据见[四路实测与逐次审计](../../docs/evaluation/results/FAIR-RESULTS.md)。

| 问题 | 实测结果 | 阅读 |
|---|---|---|
| 能否在一秒内核对七支的缓存物理页？ | 同一快照连续五批，派发到去重结果可用中位 924.777 ms；最慢批余 40.747 ms，不含挂载探针。 | [测量结果](docs/MEASUREMENT_SUMMARY.md) |
| 工具运行时能否区分宿主驻留与 guest 缓存？ | Prettier GRPO 有 189/189 个动作后核对点。同次分解中，约 99.8% 的动作点宿主 PSS 峰值来自 Guest RAM；guest 自己的已用峰值中约六成是缓存与缓冲区。 | [指标口径](docs/HOST_PHYSICAL_METRICS.md) |
| 推理空窗是否值得还页？ | 七沙箱 TVcache、每窗 4 秒：两任务各三轮，规整相对等时等待均降低 PSS 峰值、加权均值与积分。原生 DAMON 水位不是文件缓存上限。 | [缓存控制结果](docs/PAGE_CACHE_CONTROL_SUMMARY.md) |

旧分支和归档标签属于并入本项目前的独立仓库，详见[来源记录](docs/adapt/PROVENANCE.md)。
