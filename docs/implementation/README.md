# 第二部分：代码实现、接口手册与实验开发指南（Implementation Guide）

> 当前四路实验见[任务采样与回放](../../evaluation/README.md)和[九组实测](../evaluation/results/FAIR-RESULTS.md)。本篇所述同栈 Firecracker 与独立文件系统实验沿用各自的历史条件。

本部分面向**需要阅读源码、二次开发、编译部署、运行回归测试以及接入新实验**的开发者与研究者。与第一部分（[系统设计](../design/README.md)）的论文式视角互补，这里直接给出精确的文件路径、数据结构、协议定义、构建命令与新实验接入模板。

---

## 按需求快速跳转

| 你想做什么？ | 直接查阅 |
| :--- | :--- |
| 理清仓库目录、定位某项功能在哪几个源文件实现 | [01. 项目代码结构详解](01-codebase-guide.md) |
| 查阅 ioctl 编号、MMIO 寄存器、QMP / Unix Socket / VSOCK 协议或所有消融环境变量 | [02. 核心接口与协议手册](02-interfaces-and-protocols.md) |
| 从零搭建环境、编译 `idaxfs` 或 `IDAX_sandbox`（含增量重编与 Git 1 MiB 规范） | [03. 环境准备与完整构建指南](03-build-and-environment.md) |
| 运行单元测试、KASAN/KCSAN、P0–P4 铁证测试或注入故障边界 | [04. 测试与验证体系](04-testing-and-verification.md) |
| 复现论文实验（E1–E4 / Round 3）或**编写并接入一个新的实验脚本 / 新工作负载 / 新消融开关** | [05. 实验复现与新实验接入指南](05-extending-experiments.md) |

---

## 仓库核心演进里程碑索引（Git 提交历史速查）

如果希望结合 `git log` / `git show` 追踪某项设计是如何一步步演进出来的，可对照以下关键提交节点：

| 里程碑 | 关键提交范围 / 节点 | 对应核心代码演进 |
| :--- | :--- | :--- |
| **A1–A8（存储与目录原型）** | `d76b91d1` → `86427393` | `idaxfs/src/{catalog,view,index_store,shared_pages,writable,checkpoint,branch,repository}.rs` |
| **A9–A13（Guest DAX 与写隔离）** | `fd521fa2` → `1b53b725` | `idaxfs/linux/idax/{idax,upper,mmap,checkpoint,ready}.c`、`linux/qemu/idax.c`、KCSAN 修复（`03edf24d`） |
| **A14 & P17–P20（驻留写与流水线）** | `90c29f70` → `2147d1dc` | `overlay_upper.rs`、`handoff.c`、`stage.c`、`pool.c`、异步交接与延迟 mmap 切换 |
| **Native 架构与 18 场景矩阵** | `8aafdcb5` → `013cfe32` | `native_cache.c` + `.inc`、`native.rs`、4 KiB radix 索引、双窗口、`BlockGC`、`core_agent_suite.py` |
| **Round 2 & Round 3 优化** | `dea72df4` → `9f242d4c` | `handoff_source_only`、`handoff_lazy_windows`、`x-idax-window-policy`、`cpu_profile.py`、`window_profile.py` |
| **Firecracker / AgentENV M1 移植** | `9f242d4c` | `IDAX_sandbox/` 完整建立：Platform-MMIO、`src/firecracker/idax.rs`、显式 `zeroed` RAM、`guest-helper`、`broker.py`、`P0–P4` |
| **M1.5 Fork 时延优化** | `dd92ea92` | `IDAX_VSOCK_RECONNECT=fast`、`IDAX_RESTORE_PREFAULT_BYTES=131072`、跨进程 `fork_timing` 时间线 |
| **Paper Evaluation（E1–E4）** | `bb6ce1e5` | `IDAX_sandbox/scripts/paper_eval/`、`IDAX_RAM_ZEROED`/`IDAX_CAPTURE_HANDOFF`/`IDAX_IMAGE_GC` 开关与 40 组评估结果 |
| **`fork_compact` 闭环优化（F1–F4）** | `b1fe442d` | `guest-helper` VSOCK 回复缓冲与 `prepare-source-batch` 重叠、`src/agentenv/native_gc.rs`、`src/guest/native_drain.inc`、`src/storage/shared_compact.rs`、`tests/{fork_compact,p3_compact}.py` 与 F1–F4 评估 |
| **`rust_broker` 进程内控制器与 VSOCK 共享预算（B1–B3）** | 当前分支最新提交 | `src/agentenv/{broker,broker_io,broker_capture,broker_tests}.rs`、`src/storage/{combined,native_combined_tests}.rs`、`scripts/native_runtime.py`、`IDAX_BROKER_IMPL`/`IDAX_NATIVE_COMBINED_START`、VSOCK 共享截止时间重连与 B1–B3 / B1-vsock 评估 |

---

> **上一部分**：[第一部分：系统设计](../design/README.md) · **下一篇**：[01. 项目代码结构详解](01-codebase-guide.md)
