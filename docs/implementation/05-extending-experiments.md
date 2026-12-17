# 05. 实验复现与新实验接入指南（Reproducing & Extending Experiments）

新应用实验按[当前入口](../../evaluation/README.md)组织。先在 [workloads](../../evaluation/workloads/README.md) 定义镜像、固定源码树、双向行为断言和回归。上游采样与脱敏冻结后，离线核对反馈和清理。仅在现行片段不能回答问题时增加负载。阶段专用测试和验收写入 [improvements](../../improvements/README.md)，通过共用接口复用执行与计量。

新开关要核对默认态、作用域与 guest / broker 读回。按[验收模板](../../improvements/ACCEPTANCE_TEMPLATE.md)报告机制证据、完整创建、恢复、整图和遗留成本。下文保留独立文件系统的接入方法。

## 在独立 `idaxfs/` 中扩展新实验

如果你要直接在独立文件系统原型（QEMU + KVM）上修改内核/QEMU 并开展新对照：
1. **冻结新实现快照**：完成编译后，用 `experiment_support.freeze(Path('build/my-exp-idax'))` 冻结本次内核、QEMU 与 Rust 二进制的完整副本（写入 `inventory.json`）；
2. **调整特性开关**：修改副本内的 `lightweight-features.json`（或通过 `native_e1.py` 参数覆盖）；
3. **运行指定子集场景**：
   ```bash
   cd idaxfs && source env.sh
   /usr/bin/python3 performance/scripts/core_agent_suite.py \
     --output results/my-exp/xarray \
     --implementation build/my-exp-idax \
     --counts 7 --tasks xarray-6992 --strategies bpo tvcache-parallel --pairs 2 \
     --checkpoint-diagnostic
   ```
4. **添加新微基准**：参考 `idaxfs/performance/scripts/lightweight_k1.py` / `k2.py` / `k3.py`，复用 `benchmarks/support/` 中的 `cpu_profile.py`、`window_profile.py`、`host_pages.py` 与 `agent_cache.py` 即可快速搭建具备统一 `CLOCK_MONOTONIC` 时钟与宿主 PFN 并集统计的专项实验。

---

> **上一篇**：[04. 测试与验证体系](04-testing-and-verification.md) · **返回总览**：[IncrementalDAX 技术文档首页](../README.md)
