# 新版 AgentENV 与 Static-DAX 公平对照实验

**本轮只做主实验，四组均开启 guest DAMON，统一使用锁定版 AgentENV 的参数。** 9 张冻结图 × 4 组 × 2 轮，共 72 次回放、288 路终验。所有验收都在准备阶段或这 72 次回放中完成，不另开实验批次。

本协议对应 `fair-1215`。[运行命令](../README.md#四组零驻留回放) · [验收说明](README.md) · [主报告](../../docs/evaluation/results/FAIR-RESULTS.md) · [逐次数据](../../docs/evaluation/results/fair-metrics.csv)

## 研究问题

1. **整套系统的差距还有多大？** 在四组根盘数据均使用 Direct I/O、guest DAMON 参数一致的条件下，比较新版 AgentENV 和完整 IDAX 的峰值内存、内存积分与墙钟。
2. **存储快照已经能共享私有写入时，增量 DAX 还有多少收益？** 让 S 和 C 采用相同的存储封层和恢复路径，去掉旧 S 复制私有层的开销。两组只改变增量正文能否映射到 guest，以及能否主动交接已驻留页。
3. **收益取决于何时分叉吗？** 对每个切点记录写入是否已经完成、哪些后继访问同一版本，以及这些访问是否在时间上重叠。把写前分叉、写后分叉和无分叉分开报告。

| 组别 | 构建和 guest 回收 | 存储与内存快照 | 允许通过 DAX 映射的文件数据 |
| --- | --- | --- | --- |
| A | 新版 AgentENV，DAMON 开 | 上游原生快照和 RAM CoW，保留自然回收行为 | 无 |
| A-drop | 与 A 同一构建，DAMON 开 | 保存前仅在所属 guest 额外执行一次同步和文件缓存清理，随后走 A 的流程 | 无 |
| S | Static-DAX，与 C 同一构建，DAMON 开 | 存储封层、共享只读来源、独立新写层、RAM CoW | 仅初始基底，关闭主动页交接 |
| C | 完整 IDAX，与 S 同一内核、VMM 和工具盘，DAMON 开 | 同 S | 初始基底及符合条件的增量来源，开启主动页交接 |

**主要归因看 S 与 C。** 两者的差值包含增量映射和主动交接的合计效果。A 与 C 比较整套系统，包含上游版本、内核、VMM、工具盘和存储差异。A 与 A-drop 比较 DAMON 已开启时，保存前额外清理的总影响。各项差值不能相加，本实验也不单独估计 Direct I/O 或 DAMON 的贡献。

## 锁定新版 AgentENV

以 2026-12-15 制定方案时核对的 [AgentENV 主线提交 `69097cfab4318594ef783d17b7b235553b149d20`](https://github.com/kvcache-ai/AgentENV/commit/69097cfab4318594ef783d17b7b235553b149d20) 为 A 和 A-drop 的版本，也是四组 DAMON 参数的唯一来源。若开跑前更新主线，须同时更新四组的参数、监控区间计算规则和验收值，重新冻结完整提交与依赖。一个批次内禁止跟随移动的分支。

- 单独构建上游 server、aenv 和 ublk daemon，记录源码提交、构建命令、二进制 SHA-256 和运行时实际路径。该提交配套 Firecracker `1.15.1-patch-v3`、x86_64 guest 内核 `6.18`、tools `0.1.2` 和 envd `0.5.15`。工具盘来自 OCI 镜像，锁定 digest、挂载方式和全部实际后备文件。若转为只读 ext4 以适配零驻留检查，须校验内容并明确记录此差异。
- S 和 C 共用基于 [`0d9027e3` 的 IDAX 集成栈](../../IDAX_sandbox/config/sources.lock.json)，对两组应用相同的实现变更。保留历史构建和回执。整套系统对比须同时标明两侧版本。
- 关闭 KSM、资源池和启动预热。使用本地已转换的镜像与本地快照库，关闭联网、远程拉取和后台下载。A 与 A-drop 共用同一份预制镜像，S 与 C 按实际转换参数分别预制并核对基底内容。

### Direct I/O 分层核验

上游已经实现写层直接 I/O。[默认配置](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/config/default.toml#L380-L395)和[生成的 OverlayBD 配置](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/src/deps/mod.rs#L821-L827)对写层和只读层使用两个独立开关。旧实验的 A-lower 只覆盖后者。

| 位置 | 新批次设置 | 需要保存的证据 |
| --- | --- | --- |
| 活动写层 | 在 `[ublk.overlaybd]` 中设置 `upper_direct_io = true`，保持 `runtime_upper_mode = "hybridLogStructured"` | 根盘配置 `upperDirectIo=true`，每次打开的 `upper.data` 都有 `O_DIRECT` |
| 本地只读层 | 服务写出配置后、daemon 首次加载前，仅对根盘 `--global-config` 设置 `ioEngine=2` | 实际配置路径和值，基底、封存层和恢复层每个正文来源的 `O_DIRECT` |
| 其他路径 | 记录 Firecracker 根盘参数。保留上游 RAM 快照、索引、工具盘和 resize 的独立策略 | 分列 VMM 参数与后端文件标志，注明各自覆盖范围 |

[根盘配置启动器](../rollout/vm/upstream_io.py)和[运行时文件核验](../rollout/vm/root_io.py)分别负责配置与验收。上游[写层打开路径](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/storage/overlaybd/src/image/image_file.rs#L740-L784)与[只读层打开路径](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/storage/overlaybd/src/image/image_file.rs#L805-L821)已支持所需模式，无需重写 I/O 引擎。

**在冷启动、父路每次封层后、子路恢复后分别核验。** 从该 sandbox 的活动根盘配置枚举所有正文来源，按设备号和 inode 匹配所属 daemon 的 `/proc/<pid>/fdinfo`，核对实际 flags。覆盖 `runtime-layers` 下的 `snapshot.commit`、压实后可能出现的 `managed-base.commit` 和快照库硬链接。只匹配文件名会漏检，汇总整个 daemon 又可能混入兄弟 VM 和 RAM 设备。缺证据、有缓冲式正文或压实后回退时停止该组并保留回执。结论限于已验证的根盘数据路径。

### 四组统一 DAMON 参数

从该提交的 [`config/default.toml`](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/config/default.toml#L33) 提取全部 `damon_reclaim.*` 和 `page_reporting.*` 启动参数，保存一份公共配置供 A、A-drop、S、C 复用。生成启动命令时替换各自旧值，每个键只出现一次。四组都开启 Firecracker Free Page Reporting。下列参数分行展示，实际传入同一条内核命令行。

```text
page_reporting.page_reporting_order=6
damon_reclaim.enabled=Y damon_reclaim.min_age=100000
damon_reclaim.quota_ms=20 damon_reclaim.quota_sz=1073741824 damon_reclaim.quota_reset_interval_ms=500
damon_reclaim.wmarks_high=990 damon_reclaim.wmarks_mid=990 damon_reclaim.wmarks_low=200
damon_reclaim.skip_anon=Y damon_reclaim.wmarks_interval=1000000
```

另按 [AgentENV 的 x86_64 监控区域计算规则](https://github.com/kvcache-ai/AgentENV/blob/69097cfab4318594ef783d17b7b235553b149d20/src/sandbox/firecracker/sandbox.rs#L2882-L2946) 补齐两个动态参数。相同任务的四组使用相同区间。S、C 的集成栈若未自动追加，须由配置生成器补齐。

| 任务 | 每 VM 内存 | `damon_reclaim.monitor_region_start`（字节） | `damon_reclaim.monitor_region_end`（字节） |
| --- | ---: | ---: | ---: |
| HF、C4 | 8 GiB | 4096 | 9663676416 |
| Xarray | 2 GiB | 4096 | 2147483648 |

**验收方法**

1. [配置生成](../rollout/backends.py)、[参数核验](../rollout/vm/damon.py)和[离线审计](audit.py)对四组统一要求 `enabled=Y`。保留历史批次原有校验规则。
2. 对每台 VM 核对实际内核、Firecracker 的 Free Page Reporting 和完整启动参数。冷启动时复用已有 guest 能力检查，从 `/sys/module/damon_reclaim/parameters/` 逐项读回上述 DAMON 参数及监控区间，确认 `kdamond_pid > 0`，另核对 `/sys/module/page_reporting/parameters/page_reporting_order`。恢复时关联父快照的配置回执，在已有的终验阶段复核 guest 参数和工作线程，避免在恢复后首个工具前插入探针。
3. 将期望值和实测值写入每次回执。参数缺失、重复、与上游不符或工作线程未运行时，停止并保留失败记录。回收计数可用时记录其变化，缺失时标为未观测。四组可回收的普通文件页数量不同，实际回收量允许不同或为零。

### A-drop 额外清理

沿用 [A-drop 的归属与时序检查](README.md#a-drop-的干预与验收)，将 guest 内核身份检查适配到锁定的新内核。只在目标 VM 内执行 `sync()` 并向 `/proc/sys/vm/drop_caches` 写一次 `1`，计入墙钟。分别记录同步、清理、快照创建、后续重读及残余缓存。禁止清理宿主全局缓存。清理成功仍可能保留映射页和 RAM 快照共享。

## Static-DAX 保留存储 CoW

旧 S 关闭 `IDAX_INCREMENTAL_SEAL`，走 [flush 与私有层复制路径](../../IDAX_sandbox/src/agentenv/broker_capture.rs)。全量复制来自这条实现路径。限制 DAX 映射范围本身不要求复制。新 S 按以下方式实现。

1. **保存与恢复共用 C 的路径。** S、C 都开启 `IDAX_INCREMENTAL_SEAL`，保存时封存当前写层并发布不可变索引，父路切到新的可写层。恢复时引用同一组只读来源，各分支拥有独立可写层。保持 Rust broker、合并启动、压实、硬链接、GC、RAM 快照和持久化语义一致。
2. **独立控制 guest 可映射的正文。** 在[根映射发布](../../IDAX_sandbox/src/agentenv/broker.rs)处按初始基底身份筛选。S 仅发布基底为可映射正文，其他来源保留存储索引和生命周期，在 guest 标为不可映射，缺页经普通块设备读入 guest RAM。可用设备号和 inode 跟踪硬链接，校验恢复及压实后的槽位复用。仅关闭 `IDAX_CAPTURE_HANDOFF` 仍可能在后续缺页时映射增量数据。
3. **S 关闭主动交接，C 保持开启。** S 的安装页数必须为 0。C 允许安装页数为 0，保留实际计数。两组都允许 RAM CoW 共享保存时已有的文件页。禁止为制造差异主动清空 S 的 guest 缓存。

每次保存及恢复核对快照 ID、根代次、来源身份和有效字节、guest 根提交确认、可映射与不可映射槽位、活动写层身份、交接页数及复制字节。两组的**整层私有正文复制均应为 0 B**。正常写回、元数据写入和压实 I/O 单列。恢复出的兄弟分支必须能读到保存前内容，任一分支覆盖后不影响其他分支。[DAX 审计](../rollout/vm/dax_evidence.py)按批次使用各自的封层和复制规则。

## 重跑范围与执行顺序

使用 [plan.csv](plan.csv) 的九张冻结图、事件摘要、工具命令、分叉点、终验和轮次顺序。保留[分叉时机调查](../../docs/evaluation/analysis/fork-behavior.md)中的切点分类。无需重新采样模型、生成 TVCache 树或重做静态轨迹调查。四组的运行配置均有变化，全部在同一新批次重跑并逐轮配对。

| 任务 | 每 VM 资源 | GRPO | BPO | 离线 TVCache |
| --- | --- | --- | --- | --- |
| HF | 2 vCPU、8 GiB | 四个冷根 | r1@2，已复制权重 | r1@2 在复制前，r1@6 和 r2@5 在复制后 |
| C4 | 2 vCPU、8 GiB | 四个冷根 | r1@2 | r1@1、r1@3、r3@4 |
| Xarray | 2 vCPU、2 GiB | 四个冷根 | r1@2 | r1@1、r1@5、r2@9 |

`r2@5` 表示第 2 路完成第 5 轮工具后保存。C4 和 Xarray 的切点均早于各自首次主要写入。HF 两棵子树各自复制的权重按两次独立写入统计。分叉后的修改只可能被此后从该路产生的后继继承。

1. **准备。** 在 `cpu-15` 上沿用[原实验的目标文件和离线输入](../README.md#四组零驻留回放)。为新协议建立独立批次、构建清单、镜像键与配置标识，将实际参数绑定到准备、运行、续跑和报告。预制 3 个任务各 3 份镜像，核验四组共 12 个引用。测量时禁止转换或下载。
2. **配置预检。** 逐任务比较四组生成的 DAMON、监控区间和页报告参数，与锁定的上游配置逐项核对。发现差异时先修正配置。将写入隔离、封层前后 Direct I/O、恢复后 DAMON 和 S 映射范围的检查纳入主实验对应事件的回执审计。
3. **正式回放。** 逐图串行跑四组，第二轮反序。每次服务就绪后按[原零驻留协议](README.md#每次回放前验收镜像零驻留)逐文件驱逐并用 `mincore` 验证镜像、内核、工具盘及数据后备逐项和合计均为 0 B，随后立即计时。组内不再驱逐。模型等待为 0，每个快照后停留 100 ms，沿用 100 ms 轻量采样，计时覆盖终验与回收。
4. **核账。** 9 图 × 4 组 × 2 轮，共 **72 次正式回放、288 路终验**。预计 144 次根 VM 冷启动、96 次快照、144 次恢复、3,920 次工具执行。A-drop 共 24 次清理，GRPO 为 0。逐路核对终验、共享前缀反馈和私有反馈差异。任务失败进入分母。系统或审计失败保留原回执、失败阶段和重试原因，确认清理后再重试。

## 结果判读与交付

- 按批次、事件摘要、场景和轮次配对，逐场景列两轮原值及均值。主指标为宿主 cgroup 的 `memory.peak`、内存积分（GiB·s）和整图墙钟。报告 A → C、S → C、A → A-drop 的节省率 `1 − 目标组均值 / 参照组均值`。同时列快照创建、恢复至可执行、首次工具读写、总 I/O、终验与清理开销。两轮仅作描述性比较。
- **先看 GRPO。** 没有快照时，S 和 C 不应因增量映射产生差距，A-drop 也不应发送清理请求。若同栈差异已明显，先排查镜像驻留、构建或运行顺序。
- **再看切点。** 将新增有效数据量、实际交接和后继重读并列。若收益集中于 HF 写后切点，结论限于有可复用中间状态的工作流。若新 S 与 C 接近，报告在已有存储 CoW 和基底共享下测得的有限增益。保留无收益和退化场景。
- **限制归因范围。** 本轮观测整组资源和回放行为。峰值、存储 inode 和 guest 的 `Cached` 均不足以证明回收后各分支是否仍共享同一物理页。
- 新回执写入 `evaluation/.artifacts/ablation/<新批次>/`。主报告与逐次 CSV 使用新文件名，附上四组的 DAMON 参数核对结果、构建版本、失败记录及未验证项。旧批次的报告、原始回执和构建仅在实验机留作追溯，报告路径为 `evaluation/.artifacts/ablation/zero-1215/RESULTS.md`。
