# 实验工具

最新 Agent 文件操作对比使用 [performance/scripts](../performance/scripts/README.md)。这里保留历史微基准、底层支持代码和回归测试依赖。

在项目根目录执行。当前结果见 [performance](../performance/README.md)，配置与边界见[实验配置](../performance/CONFIGURATIONS.md)。目录只保留运行、验证和重建结果所需的入口及依赖；结果、VM 盘和生成的二进制分别放在 `performance/`、`runtime/`、`build/`。

| 目录 | 职责 |
| --- | --- |
| [experiments](experiments/) | 实验入口：`case.py` 单条件，`write_case.py` 首次写／同步，`write_matrix.py` 首次写矩阵，`supplement.py` 读写／内存／checkpoint 矩阵，`memory.py` 内存，`frequency.py` 调频保存恢复 |
| [workloads](workloads/) | C 负载和头文件：普通读写、持续／突发、触页、handoff、性能探针 |
| [guest](guest/) | VM 内入口及启动脚本，加载共享模块后执行内容和跨代检查 |
| [support](support/) | VM 调度、控制协议、guest 共用逻辑、基线封装、资源／页采集；由实验入口调用，部分也被正确性测试复用 |
| [reporting](reporting/) | `collect.py` 汇总原始记录，`check_evidence.py` 核对实际覆盖，`summarize.py` 生成表格／CSV，`plot_comparison.py` 导出图，`archive.py` 打包；`write_report.py`、`current_report.py` 为汇总模块 |
| [probes](probes/) | 已使用的独立校准：发布 worker 堆、cgroup IO、OverlayBD FLUSH；Rust 诊断示例的 Cargo 入口也在此处 |
| [fixtures](fixtures/) | OverlayBD 镜像生成与基线版本／补丁 |

常用命令：

```bash
python3 benchmarks/experiments/write_case.py --system idax --variant pool-huge --output results/new/write
python3 benchmarks/experiments/case.py --system overlaybd --kind read --core --threads 1,4,16 --output results/new/read
python3 benchmarks/experiments/memory.py --systems idax,overlaybd --vms 4 --inplace-seal --output results/new/memory
python3 benchmarks/reporting/summarize.py
```

性能实验串行执行，运行前检查 KVM／内核／QEMU 版本和 CPU 绑定。`--dry-run` 可查看矩阵命令；不要直接续跑目录整理前的输出目录，因为原始命令记录保留旧路径，续跑会检查命令完全一致。新测量使用新目录。

本次删除了已被 `supplement.py` 替代的 `compare.py`、已被统一汇总覆盖的 `diagnose.py`，以及无现有调用者的 `prepare_prettier.py`。保留 `range_fairness.c`、`handoff.c` 等正确性测试依赖，未将它们当作历史杂项删除。采集时的路径和源码哈希保留在原始证据中，移动映射另存环境记录。
