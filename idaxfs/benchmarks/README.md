# 底层实验支持

关键性能实验统一从 [performance/scripts](../performance/scripts/README.md) 运行，配置、命令和结果见 [performance](../performance/README.md)。本目录提供共用负载、VM 支持和诊断组件。

| 目录 | 职责 |
| --- | --- |
| [workloads](workloads) | C 负载：普通读写、持续/突发、触页、handoff 与性能探针 |
| [support](support) | VM 调度、控制协议、guest 逻辑、基线封装及物理页采集；供性能与语义测试复用 |
| [guest](guest) | VM 内入口、启动和内容检查 |
| [probes](probes) | worker 堆、cgroup IO、OverlayBD FLUSH 等瓶颈诊断 |
| [fixtures](fixtures) | [OverlayBD 镜像生成](fixtures/overlaybd_fixture.rs)与[独立实验的三份固定输入](fixtures/sparse-agent/README.md) |
| [experiments](experiments) | 历史微基准入口；定位具体瓶颈时按单条件调用 |

构建产物放在 `build/`，运行盘放在 `runtime/`，新测量放在 `results/`。正式对照串行执行，双方使用相同输入、CPU 放置、guest 配置和同步边界。逐轮统计由 `performance/scripts/core_agent_report.py` 生成。

AgentENV 源码和持久化补丁按[存储依赖说明](../dependencies/README.md)准备。核对旧版 `2998bdfe` 的补丁与构建记录时，在仓库根用 `git ls-tree -r ba5f5826 -- idaxfs/benchmarks/fixtures/agentenv/` 查找原文件。
