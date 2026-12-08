# `rust_broker` 优化阶段（进程内 Rust Broker 与零冷启动存储就绪）

本目录保存 `IDAX_sandbox` 在 `fork_compact` 之后的定向延迟与内存优化计划：

- [完整执行与测试计划](idax_firecracker_rust_broker_plan.md)：面向 Codex 的四阶段实施路线、零退化红线、Rust Broker 架构约束、可选 `idax-native` 合并启动 A/B 及 B1–B3 验证矩阵。

### 目标一览
1. **消除每沙箱 `python3 broker.py` 冷启动开销（~102–114 ms early / ~56–58 ms late）**：将 `scripts/broker.py` + `control.py` 下沉为 AgentENV 进程内 Rust 模块 `src/agentenv/broker.rs`（保留 `IDAX_BROKER_IMPL=rust|python` 开关作同二进制干净 A/B 对照）；
2. **消除 4 并发 Python 进程驻留内存且严格零退化**：全程使用 `spawn_blocking` 不阻塞 Tokio、RAII `OwnedFd` 保证 `native_server_fds() == 0`，并保持 `idax-broker.sock` 诊断兼容；
3. **可选压榨 `idax-native` 二次启动开销**：以 `IDAX_NATIVE_COMBINED_START=on|off` 实证评估单进程 `native-serve-hybrid` + `--ready-fd` 管道通知，力争将 `child_storage_broker` 压缩至 `≤ 25–40 ms`（反超 OverlayBD），推动 Xarray `early fork` 与三仓库 `late fork` 全面追平或领先基线。

实现、复现命令与验证入口见 [experiment/README.md](experiment/README.md)；[报告](experiment/report.md)、CSV、SVG 与机器可读检查均位于 `experiment/`。原始 `runs/` 留在本地，不进入 Git。默认 `IDAX_BROKER_IMPL=rust`；合并 native 启动的默认值及两轮 A/B 依据见 [decision.json](experiment/decision.json)。
