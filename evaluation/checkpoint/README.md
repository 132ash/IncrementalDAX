# 检查点诊断与复算

[当前回归](tests/)覆盖页来源、探针、生命周期和回放证据。[镜像与页解码](tests/test_checkpoint_pages.py)共用一套 LSMT 夹具。[guest 流式读取](tests/test_guest_stream.py)依次验证原实现、fast、sequential 和 window，各版本独立应用补丁并编译。历史报告的测试见[归档](../archive/checkpoint/tests/)。

## test1-e2e 的页级诊断

[诊断采集](rollout/diagnose.py)与[计时](../workloads/common/replay/cost.py)分批运行。[事件流](rollout/streams.py)记录工具与父代封存区间，[版本](rollout/versions.py)和[读者](rollout/readers.py)确定同一页是否仍有效，[配对](rollout/pages.py)按版本、进度和完整读者集合比较 S、D、I。未对齐或观察不到的页单列。详见[观测方法](rollout/OBSERVATIONS.md)和[Maven 证据](../test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md#分叉后的物理文件页)。

使用 `evaluation/run.sh e2e "$D" report "$D/recomputed"` 从已有回执复算。只检查公开数据时用 `evaluation/run.sh e2e verify`。历史报告已归入 [archive/checkpoint](../archive/checkpoint/)，内核探针、共用执行器和仍在使用的微基准留在本目录。

## 早期检查点与独立诊断

[统一命令](../README.md) · [普通文件与 pmem](files/README.md) · [内核探针](probes/README.md) · [离线复算](#离线复算)

## 如何定位保存和恢复中的开销

[五系统主实验](../docs/README.md)使用[八任务的 24 张冻结图](../archive/workloads/README.md#epcc-八任务运行图)。TrEnv-X 一行表示同栈仅共享基础镜像的 S，IDAX 一行使用锁定的完整配置。按组提前制备镜像，核对后备身份与零驻留、宿主平稳及残留资源，排除模型等待。主表分别统计整组内存、宿主 page cache、工具、保存与恢复、端到端耗时。下列方法适用于单独定位异常，主表不加入组件消融、旧片段成本或逐页追踪开销。

1. **还原产生状态的前缀。** 按图摘要、切点、分支和工具序号对齐慢样本与对照。先区分分叉前的发布与分叉后的重读，记录输入规模、实际重读的版本和区间。保留原命令、失败分支、同步点和释放顺序。图内不添加等待、强制写回、预热或清缓存。
2. **定位冻结阻塞。** 分开统计新建、增长、覆盖和截断，分别按次数和字节统计连续写。核对冻结前的在途写回、冻结内排脏、日志提交、块请求、FLUSH、封层和发布。以实际请求的起止时刻判断关键路径，嵌套和并行区间不可直接相加。提前写回还要看重复弄脏、额外 I/O 与工具时间。
3. **从写入追到 RAM 归还。** [现行交接](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md#实现与边界)根据本代写入位图定位候选，安装前复核版本、映射和页状态。分开记录候选、失效、安装、旧页归还确认、忙页和失败回退。暂停后复核原 GPA 的复用与 RAM 导出，区分正文、显式 ZERO 和继承父层的空洞。保留未确认页与未知项。归还确认页次不能直接折算成节省的物理字节。
4. **分清释放与重读。** 分别观察 guest 文件页、快照 RAM 和宿主封存来源的驻留，按[宿主统计边界](../AgentSandboxBench/docs/HOST_PHYSICAL_METRICS.md)避免重复计数。对后继未再读取、立即读取和跨代重读的区间分别核对。S 也能继承父 RAM 热页。判断跨分支物理共享时须核对同一版本、偏移和并发读者的页身份，分开计量首读者与后续读者的缺页和读盘。父退出后检查新旧分支的读值、私有写隔离、持久性边界和引用释放。遇到错读、泄漏或恢复语义变化时保留证据并停止放大。

这些检查沿用[长程实验与 opt19 计划](../../improvements/REFERENCES.md#只读计划)的诊断方法。各计数以实际回执为准，缺测标为未知。历史脚本支持的探针和开关与主实验构建不同，不能据旧构建的逐页样本推定当前图的覆盖率。

## 单独测量一次保存和后继恢复

这里从[已有应用图](../workloads/README.md)截取两个连续保存点及其后继。用较短的真实路径回答三个问题。

- **冻结时写了多少**。用 [I/O 观测](io_probe.py) 区分冻结前与冻结内的排脏、重复写和 FLUSH。
- **交接后内存还存了几份**。用 [pages](pages.py)、[RAM 层解析](ram.py) 和[页探针](probes/README.md)追踪旧页、DAX 来源与 RAM 正文，区分零覆盖和从父层继承。恢复时核对文件、块和代次。
- **总成本是否下降**。用 [suite](suite.py) 固定同图参数，关闭逐页抽样后计时。[report](report.py) 汇总创建、恢复、内存和写入成本，并检查父退出和句柄释放。

[片段执行](run.py)复用 [workloads/runner](../workloads/runner/README.md)，无需重新采样。历史 Django PATR 沿 `g0r2 → g1r2` 保存，再核对 `g2r0` 和 `g2r1` 两个后继的版本。历史 Ruff BPO 分别测量 `trunk1` 离线构建和 `trunk2` 恢复检查后的写回积压。整图的端到端表现由 `replay` 测量。

| 目的 | [统一命令](../README.md) | 输出 |
| --- | --- | --- |
| 定位某个机制 | `diagnose`，再用 `report --partial` | 当前单元的阶段计数、页样本与恢复核验 |
| 核对文件退出和块引用 | [lifecycle](../archive/COMMANDS.md#文件生命周期) | C 片段的事件流、设备计数、冻结位图、增量来源和 Django 双后继 PFN |
| 定版对比 | `suite`，再用 `report` | 同图成本表、切点分解和对照差值 |
| 查已发表的数字 | [交接阶段的复算说明](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接) | 历史回执与[核账测试](../../improvements/standard-kvm/tests) |

程序只处理已有的写回后交接。D 的原页身份、撤写和跨进程持有验证应进入[原位交接阶段](../../improvements/standard-kvm/OWNERSHIP.md)。

[版本回收构建](../setup/README.md#版本回收实验)也可用 `lifecycle`。从该安装自己的 `probes` 取模块，保存并核对设备协商、实际挂载、native 请求顺序与封层策略。配套的[复算入口](../../improvements/standard-kvm/results/EVIDENCE.md#版本回收)区分显式 ZERO、覆盖和搬迁。原构建的诊断继续使用原模块和原复算。

## 离线复算

在仓库根使用 `evaluation/run.sh` 加下表参数。命令只读回执，不启动 VM。使用绝对路径和各自的新输出目录，保留私有输入在仓库外。命令沿用调用者权限。读取原测量机受限批次时，可用 `sudo -n evaluation/run.sh`。压缩的观测包先在独立目录解包，保留 `replay/<图名>/C` 层级。

| 参数 | 所需回执 | 复核内容 |
| --- | --- | --- |
| `edges-report DJANGO_BATCH RUFF_BATCH OUT` | 两个 `lifecycle` 批次 | [文件写入、截断、后继共享](../archive/checkpoint/edges.py) |
| `layout-report BATCH OUT` | `ruff-patr-long --trace-layout` | [布局、失效与分组](../archive/checkpoint/layout.py) |
| `retained-report GRAPH_JSON REPLAY_DIR OUT` | `--trace-sources` 的冻结图文件与 `BATCH/replay/图名/C` | [逐波保留根和来源并集](../workloads/runner/retained.py) |
| `content-report BATCH OUT` | `ruff-patr-long` 和 `django-patr` 的 `--trace-content` | [同批封层内容](../archive/checkpoint/content_report.py) |
| `writer-report BATCH OUT` | `ruff-patr-long --trace-writers` | [写入者、写回窗口和读取](../archive/checkpoint/writer_report.py) |
| `branch-report BATCH OUT GRAPH [GRAPH ...] [--workers N]` | 指定图的 `--trace-branches` | [同父分支含未保存路径](../archive/checkpoint/branch_report.py)，默认串行复算 |

[历史核算](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)保留批次、分母和证据。时延与资源成本使用独立的无追踪回执。
