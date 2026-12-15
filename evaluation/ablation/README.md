# 四组消融与回放验收

[公平性协议](FAIR.md) · [运行步骤](../README.md#四组零驻留回放) · [九场景报告](../../docs/evaluation/results/FAIR-RESULTS.md) · [逐次数据](../../docs/evaluation/results/fair-metrics.csv)

正式批次 `fair-1215` 在 `cpu-15` 上复用[九张冻结图](plan.csv)。每张图包含四路，四组各执行两轮，第二轮反序。一次回放从启动图计至终验、VM 退出及快照释放完成。模型等待为零，工具内的等待保留，快照后依赖该快照的下一阶段停留 100 ms。宿主每 100 ms 轻量采样一次。

## 从哪里开始

在仓库根目录运行 `evaluation/run.sh ablation report --check-docs` 可从本机已有回执核对发布结果。下一轮实验见[优化计划](../../docs/direction/next_step.md)。

| 工作 | 入口 |
| --- | --- |
| 准备构建和镜像 | [上游构建](setup/provision.py) · [集成构建](setup/build_integrated.py) · [基底校验](setup/base.py) |
| 运行冻结计划 | [九张图](plan.csv) · [输入校验](plan.py) · [预检和执行](run.py) |
| 核对并发布 | [回执审计](audit.py) · [生成报告和数据表](report.py) |
| 解释实验数据 | [分叉与访问](analysis/fork_timing.py) · [guest 状态](analysis/guest_report.py) · [根盘状态](analysis/storage_report.py) · [HF 内存层](analysis/hf_memory.py) |
| 单独检查 XFS reflink | [探测脚本](probes/hf-reflink.sh) · [页计数](probes/hf-reflink.c) · [观测结果](../../docs/evaluation/analysis/hf-reflink.txt) |

## 四组分别测什么

| 代号 | 构建与存储 | 保存与恢复 |
| --- | --- | --- |
| A | [锁定的 AgentENV](../../IDAX_sandbox/config/agentenv-fair.lock.json) `69097cfab431`，OverlayBD | 上游快照与 RAM CoW，保留自然回收 |
| A-drop | 同 A，共用预制镜像 | 每次快照前仅对所属 guest 增加一次同步与文件页回收 |
| S | [集成栈](../../IDAX_sandbox/config/sources.lock.json) `0d9027e3c4e3`，Static-DAX | 封层并共享只读来源，只有初始基底允许 DAX 映射，关闭主动交接 |
| C | 与 S 共用构建，完整 IDAX | 同样封层和恢复，增加合格增量来源的 DAX 映射与主动交接 |

四组均开启相同的 DAMON 和 Free Page Reporting，根盘正文均使用 Direct I/O。A → C 比较整套系统，包括不同的 guest 内核、VMM、工具盘和存储实现。S → C 衡量增量映射与主动交接的合计效果。A → A-drop 衡量额外清理的总影响。对每项开销，先按场景和配置求两轮均值，再计算 `1 − 目标均值 / 参照均值`。负值表示开销上升。

## 输入和执行图

[输入校验](plan.py)从 `evaluation/.artifacts/` 读取 GRPO、BPO 的 `sampling/<任务>/<采样批次>/frozen/` 和离线 TVCache 的 `hist-1214b/oracle/<任务简称>/`。逐图核对任务、终验、资源、镜像、工具、摘要、前缀树与切点。运行时不采样、不重编树、不下载或转换镜像。

| 策略 | 冷根 | 快照 | 恢复 | 每次 A-drop 清理 | 分路规则 |
| --- | ---: | ---: | ---: | ---: | --- |
| GRPO | 4 | 0 | 0 | 0 | 四个独立冷根同时到达，用于观察同栈波动 |
| BPO | 1 | 1 | 3 | 1 | 独立采样。第 1 路第 2 轮工具后保存，主干终验并退出后恢复三路 |
| 离线 TVCache | 1 | 3 | 3 | 3 | 复用 GRPO 轨迹，实际分歧处原路继续，另一路从快照恢复 |

[切点分析](../../docs/evaluation/analysis/fork-behavior.md)区分写前和写后分叉。两棵子树分别复制的权重属于两个版本。首条工具窗口的根盘读量包含预读和后台流量，命令重叠只表示可能同时访问。两者都无法确认物理页共享。

## 每次回放前验收镜像零驻留

1. [批次预检](run.py)核验两个构建、三项任务各三份预制镜像和四组共 12 个引用。S、C 按转换参数分别预制。[基底校验](setup/base.py)只屏蔽经格式校验的转换 UUID，逐文件比较 `base.data`、`base.index`、`root.nodes` 的 SHA-256。
2. 上一回放已清理后，安装本次预制镜像，核对硬链接和清单，启动服务并完成预检。KSM、联网、资源池、后台下载和预热均关闭。服务启动不执行全机清缓存。
3. [逐文件同步和驱逐](../AgentSandboxBench/scripts/zero_residency.py)覆盖 OverlayBD 层、guest 内核、工具盘、原生基底和预制写层，按设备号和 inode 去重。用有权限的 `mincore` 检查全部文件，在 `pre-run-backing-residency.json` 保存前后字节数、文件身份和时刻。
4. 每个文件与合计均为 0 B 才立即计时。每次四路回放只检查一次，GRPO 四个冷根共用该起点。图内允许自然缓存和共享。`cold=false` 表示没有清除全机缓存，根 VM 仍用 `start --cold`。

## 运行时核验

- [DAMON 与页报告](../rollout/vm/damon.py)核对[同一套参数](FAIR.md#四组统一-damon-参数)、VMM 配置、guest 命令行、内核、13 个参数读数和工作线程。恢复时继承冷根配置，在终验复核，首条工具前不插入 guest 探针。分支回收计数相对冷根计算，含公共前缀，不能直接相加。缺失计数标为 `unobserved`。
- [根盘 I/O](../rollout/vm/root_io.py)覆盖冷启动、封层后的父路、恢复后的子路。按活动根盘的正文来源和存储进程比对设备号、inode 和 FD 标志。上游用 `upper_direct_io=true`、`hybridLogStructured` 和根盘 `ioEngine=2`。VMM 缓存设置另列。范围不含 RAM 快照、索引、工具盘和扩容。
- 同一冷根下的子路继承随机文件标记。每路终验时先核对继承值，再写入并读回本路标记。另核对每个活动写层的独立性。检查覆盖实际执行顺序，未穷举并发写入时序。

## A-drop 的干预与验收

[控制请求](../rollout/vm/guest_drop.py)只在 `purpose=rollout` 的快照创建前执行。确认服务归属、sandbox、目标 guest 内核、权限及 `boot_id` 后，在该 guest 内执行 `sync()`，向 `/proc/sys/vm/drop_caches` 写一次 `1`。保留同步前、同步后和清理后的 `/proc/meminfo`，若有 `drop_pagecache` 则核对其增量为 1。收到回执就发起快照请求。

单列控制、同步、清理、创建前间隔、纯创建和后续重读，全部计入墙钟。`Cached` 的有符号变化只反映 guest 总量。映射页可能留下，恢复分支也可能共享 RAM 快照后备。清理动作和物理页共享须分别判读。

## Static-DAX 的实现边界

S、C 均用 Rust broker 和 `IDAX_INCREMENTAL_SEAL=on`。[封层](../../IDAX_sandbox/src/agentenv/broker_capture.rs)后发布不可变索引，父路和各恢复路分配独立可写层。两组保留相同的 RAM CoW、压实与 GC 策略。

[根映射](../../IDAX_sandbox/src/agentenv/broker.rs)以最初基底的设备号和 inode 判断来源。S 的 `IDAX_INCREMENTAL_DAX` 和 `IDAX_CAPTURE_HANDOFF` 均关闭，其他正文保留存储索引，在 guest 标为不可映射，缺页经块设备读取。C 两项都开启，安装页数允许为零。[逐次审计](../rollout/vm/dax_evidence.py)核对快照归属、代次、来源和有效字节、槽位、guest 根提交确认、写层与复制量。两组均要求整层私有正文复制 0 B，冻结写回、索引写入与压实单列。

## 结果替换与文档更新

[离线审计](audit.py)核对输入、矩阵、各次回执、事件、终验、监控和清理。任务失败保留在分母内。系统或审计失败需保留尝试和真实原因，清理已确认后才可重试。批次全部通过后，[报告程序](report.py)同时生成下列发布文件。

| 文件 | 内容 |
| --- | --- |
| [FAIR-RESULTS.md](../../docs/evaluation/results/FAIR-RESULTS.md) | 对照、两轮原值与均值、计时分解、异常及限制 |
| [fair-metrics.csv](../../docs/evaluation/results/fair-metrics.csv) | 72 次回放，`receipt` 相对本机批次目录 |
| [fair-cuts.csv](../../docs/evaluation/results/fair-cuts.csv) | 96 个保存事件及后继访问，含版本与重叠窗口 |
| [fair-guests.csv](../../docs/evaluation/results/fair-guests.csv) | 144 次冷启动和 288 次终验的参数与计数器 |
| [fair-storage.csv](../../docs/evaluation/results/fair-storage.csv) | 384 次根盘检查，含恢复和封层证据 |
| [fair-builds.json](../../docs/evaluation/results/fair-builds.json) | 构建、路径、摘要、预制镜像、配置与参数 |

发布时将六个文件一起复制到 `docs/evaluation/results/`，按批次里的 `headline.txt` 更新仓库和文档首页，再运行 `evaluation/run.sh ablation report --batch fair-1215 --check-docs`。旧批次按协议只在本机留存追溯材料，不能混入本轮汇总。
