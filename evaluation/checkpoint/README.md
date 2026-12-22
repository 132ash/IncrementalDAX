# 单独测量一次保存和后继恢复

这里从[已有应用图](../workloads/README.md)截取两个连续保存点及其后继。用较短的真实路径回答三个问题。

- **冻结时写了多少**。用 [I/O 观测](io_probe.py) 区分冻结前与冻结内的排脏、重复写和 FLUSH。
- **交接后内存还存了几份**。用 [pages](pages.py)、[RAM 层解析](ram.py) 和[页探针](probes/README.md)追踪旧页、DAX 来源与 RAM 正文，区分零覆盖和从父层继承。恢复时核对文件、块和代次。
- **总成本是否下降**。用 [suite](suite.py) 固定同图参数，关闭逐页抽样后计时。[report](report.py) 汇总创建、恢复、内存和写入成本，并检查父退出和句柄释放。

[片段执行](run.py)复用 [workloads/runner](../workloads/runner/README.md)，无需重新采样。Django 重点看两个后继是否读到同一版本，Ruff 重点看编译后的写回积压。整图的端到端表现由 `replay` 测量。

| 目的 | [统一命令](../README.md) | 输出 |
| --- | --- | --- |
| 定位某个机制 | `diagnose`，再用 `report --partial` | 当前单元的阶段计数、页样本与恢复核验 |
| 核对文件退出和块引用 | [lifecycle](../README.md#文件生命周期) | C 片段的事件流、设备计数、冻结位图、增量来源和 Django 双后继 PFN |
| 定版对比 | `suite`，再用 `report` | 同图成本表、切点分解和对照差值 |
| 查已发表的数字 | [交接阶段的复算说明](../../improvements/handoff/results/MEASUREMENTS.md) | 历史回执与[核账测试](../../improvements/handoff/tests/) |

程序只处理已有的写回后交接。D 的原页身份、撤写和跨进程持有验证应进入[原位交接阶段](../../improvements/page-cache-ownership/README.md)。

[版本回收构建](../setup/README.md#版本回收实验)也可用 `lifecycle`。从该安装自己的 `probes` 取模块，保存并核对设备协商、实际挂载、native 请求顺序与封层策略。配套的[复算入口](../../improvements/version-reclamation/results/MEASUREMENTS.md)区分显式 ZERO、覆盖和搬迁。原构建的诊断继续使用原模块和原复算。
