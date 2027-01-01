# 当前系统配置

[构建与制备](../evaluation/setup/README.md) · [回放口径](../evaluation/workloads/REPLAY.md) · [后续计划](README.md)

| 系统 | 执行臂 | 安装 | BPO 宿主内存上限 |
| --- | --- | --- | ---: |
| AgentENV | A | 上游 `002da420` | 32 GiB |
| TrEnv-X 同栈代理 | S | `standard-kvm-batched-report`，`946901b4` | 12 GiB |
| IDAX | C，结果列为 I | 与 S 同一安装，`--handoff indexed` | 12 GiB |

- [回放配置](../evaluation/workloads/runner/backends.py)锁定每台 1 vCPU、4096 MiB。S 保留客机缓存，I 按写入索引交接。S 和 I 使用标准 KVM 路径、`host_source=off`、缓冲式 RAM 后备和加速 RCU。
- I 使用 Linux 自动预读、共享读取和[批量空闲页报告](../idaxfs/linux/idax/standard-kvm/batched-report.patch)。宿主文件页由 Linux 原生回收。客机 DAMON 保留，见[开关读回](../evaluation/workloads/runner/vm/damon.py)。
- [三系统调度](../evaluation/workloads/common/replay/asi.py)在同一冻结图上按 S、I、A 串行执行。每图每系统一轮，四路、零模型等待。成本和峰值受预算差异影响。

[六题三图](../evaluation/test1-e2e/README.md)沿用 BPO 原回执。PaTR 和 TVCache 每张图对三个系统使用相同整组上限。C4、fastText、Maven、PDF.js 登记 32 GiB，Xarray 和 Cython 登记 12 GiB。按题复用制备镜像，独立创建运行层和快照。
