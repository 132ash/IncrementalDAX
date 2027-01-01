# 底层实验支持

[独立验证](../tests/run.py)使用本目录的设备、虚机和观测工具。应用轨迹与端到端结果见[评测入口](../../evaluation/README.md)。

| 目录 | 职责 |
| --- | --- |
| [workloads](workloads) | C 负载：普通读写、持续/突发、触页、handoff 与性能探针 |
| [support](support) | VM 调度、控制协议、guest 逻辑、基线封装及物理页采集；供性能与语义测试复用 |
| [guest](guest) | VM 内入口、启动和内容检查 |
| [probes](probes) | worker 堆、cgroup IO、OverlayBD FLUSH 等瓶颈诊断 |
| [fixtures](fixtures/) | [OverlayBD 镜像生成](fixtures/overlaybd_fixture.rs) |
| [experiments](experiments/) | 独立读写、映射和内存测试 |

构建产物放在 `build/`，运行盘放在 `runtime/`，新测量放在 `results/`。
