# 沙箱改进记录

下一阶段见[长时间、多分支探索的文件共享与优化计划](performance/README.md)。从 [b16 六图回放](../../evaluation/branching/results/b16/README.md)出发，先拆分增量映射与主动交接，再扩展搜索规模。

历史评测流程见[准备与回放](../../evaluation/README.md)、[如何采样](../../evaluation/workloads/README.md#如何采样)和[实际结果](../../docs/evaluation/results/FAIR-RESULTS.md)。统一的 [run.sh](../../evaluation/run.sh) 调用任务库与回放模块。每个任务串行独立采 4 条 GRPO 轨迹，离线编译嵌套 TVCache，另采一组 BPO。回放并发由图决定。

## 保留到主实现的改动

| 范围 | 已合入的实现与验证 |
| --- | --- |
| 捕获和恢复 | [AgentENV 集成](../scripts/apply-agentenv.py)通过[同一补丁模块](../scripts/agentenv_p3.py)安装 P3 和阶段计时。VSOCK 重连使用共享截止时间，解冻前复核事务和来源根。参见[重连测试](../tests/test_reconnect.py)和[M1.5 对照](../results/comparison.md)。 |
| 增量层与回收 | 批处理来源交接、选择性合并、NativeBlockGC 和仍被引用的来源保留。见[协议测试](../tests/fork_compact.py)及[嵌套 VM 的 C1–C3 验证](../tests/p3_compact.py)。 |
| 启动 | [进程内 Rust broker](../src/agentenv/broker.rs)和合并启动减少了每个沙箱的进程开销。每 VM 同步预填默认上限为 128 KiB。分阶段收益见[历史同栈实验](../../docs/design/07-evaluation-results.md)。 |
| 双构建与测量 | [来源锁](../config/sources.lock.json)和[构建清单](../scripts/build_manifest.py)校验来源及产物。[预制镜像](../../evaluation/rollout/prepare_images.py)与计时分离。正式数据使用宿主 cgroup 的峰值和积分，PFN census 仅用于专项诊断。 |

早期同栈实验在嵌套宿主运行，计量以分阶段 PFN 并集为主。四路实测在带 KVM 补丁的物理机运行，保留上游与集成各自的 guest、I/O 和回收配置。两批结果分开解释。

旧计划、按阶段复制的脚本与图表可从清理前的 Git 版本查阅。历史回执里的路径指向当时的目录，原始 VM 日志不随仓库发布。

~~~bash
git ls-tree -r --name-only e3e75654 IDAX_sandbox/improvements
~~~
