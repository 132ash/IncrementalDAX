# 项目目录整理验收

2026-12-17 · Codex · 基于 `9ff7608a` 及整理前的本地改动 · [项目规则](../../../AGENTS.md)

**目录整理与测试精简通过。** 日常入口为 `evaluation/run.sh test`。 现有回执从新路径复算结果一致。未改变常规系统策略，未实施 page cache 所有权转换。

## 目的与标准

为[原位交接阶段](../../page-cache-ownership/README.md)保留可运行的真实应用样例、可核验的基线和现有执行计划。要求计划原文不变、评测工具按用途维护、关键结果可复算、已淘汰选型退出当前入口。

## 具体改动

- [评测目录](../../../evaluation/README.md)按输入、采样与回放、切点验证、探针和构建分工。移除已结束的阶段脚本、重复矩阵及旧选型数据，保留仍有依赖的构建适配和回归测试。
- [阶段目录](../../README.md)集中保留关键对照、交接验收和后续计划。用[路径对照](../../REFERENCES.md)承接旧引用，校验器核对计划摘要与引用去向。今后阶段专用的测试、结果和验收随阶段存放。
- [优化清单](../../STATUS.md)区分默认 C、手选对照、显式实验与待实施机制。[工作负载手册](../../../evaluation/workloads/README.md)记录选型、上游采样、冻结与回放。统一[验收模板](../../ACCEPTANCE_TEMPLATE.md)和实验清理规则。

## 验证与效果

在本机现有安装上离线验证。对照为整理前文件和已完成批次，未启动 VM、在线采样或重跑计时。本次没有新的性能收益估计，真实应用的成本、样本量和局限见[交接验收](../../handoff/results/ACCEPTANCE.md)。

| 验收项 | 整理结果 |
| --- | --- |
| 计划保护 | 14 份计划与整理前备份的 SHA-256 一致。`evaluation/optimization/` 由 198 个文件收敛为两份保留原址的只读计划 |
| 输入和构建 | 三张完整图、两条诊断片段与两条成本片段通过校验。锁定检查覆盖 60 个文件，A 解析为 `002da4204b68`，S、M、C 为 `6be21be02761` |
| 结果复算 | 从本机 `/data/idax-opt19-next` 和 `/data/idax-opt17` 分别复算交接与重读数据。[25 张结果表](../../handoff/results/)逐字节一致，`pages.csv.gz` 解压后比较 |
| 回归 | 精简前 604 项和 420 项子测试。精简后 169 项和 21 项子测试通过，日常选其中 10 项 |
| 清理 | 过期缓存、构建中间件和闲置运行层等共释放约 61.1 GiB。该值只衡量本机磁盘清理 |

## 测试精简与目录合并

原先用 pytest 递归扫描 `evaluation` 和 `IDAX_sandbox/tests`。其中 436 项来自早期导入的 AgentSandboxBench，覆盖旧外部任务、并发调度器、统计矩阵和报告兼容。参数组合会展开成多项，`unittest.subTest` 还会单列子测试。这些数字统计的是离线断言用例，不能用来计算应用回放次数。

| 覆盖范围 | 原有项数 | 当前项数 | 取舍 |
| --- | ---: | ---: | --- |
| [AgentSandboxBench](../../../evaluation/AgentSandboxBench/tests/) | 436 | 53 | 清除独立任务注册表和旧调度、报表测试。保留服务隔离、冷启动、镜像身份、FLUSH、资源上限、取消和清理。镜像准备用例改用当前的 `host.ready` |
| [应用采样与回放](../../../evaluation/workloads/tests/) | 84 | 32 | 合并原 rollout 的 62 项和 workloads 的 22 项。移除旧事件回放器、矩阵和离线任务夹具。保留反馈与预算、冻结、分叉、根盘读写和 DAX / RAM 来源 |
| [保存与恢复](../../../evaluation/checkpoint/tests/) | 69 | 57 | 保留片段与开关、父退出、恢复版本、写回、损坏记录、页层及成本核对。页探针归入 [checkpoint/probes](../../../evaluation/checkpoint/probes/README.md) |
| [上一阶段专用检查](../../handoff/tests/) | 0 | 12 | 从 checkpoint 移来历史重读归档与发布表核账，复算代码见 [handoff/scripts](../../handoff/scripts/) |
| 沙箱构建与重连、Shale 独立存储 | 15 | 15 | 保留原有独立回归 |
| **全部** | **604** | **169** | 减少 435 项，约 72%。子测试另计 |

**验证方法与结果。** 在仓库根执行 `evaluation/run.sh test`，10 项通过，单次用时 0.53 秒。该命令已包含图检查。另分批检查其余 159 项，覆盖改动涉及的模块。测试数量按现行目录统计，表内前后位置发生过迁移。分类明细不能用来单独推算删掉了多少项。

[工作负载执行器](../../../evaluation/workloads/runner/README.md)统一采样与整图回放。[切点测量](../../../evaluation/checkpoint/README.md)复用该执行器。旧回执从新路径[复算](../../handoff/results/MEASUREMENTS.md)得到 25 张相同的数据表。构建锁、各命令所需模块导入、14 份计划摘要、链接、脚本语法与 `git diff --check` 通过。运行参数、冻结图和原始批次保持不变。

后续只在改动跨模块时扩展检查。下面列出本轮回归的完整范围，日常无需与关键检查连跑。

~~~bash
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation IDAX_sandbox/tests improvements/handoff/tests
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
git diff --check
~~~

## 原页交接前的最后整理

**保留现有构建和原始计划。** 实测的 T 构建脚本和补丁保存在 `4285065a`。 [D 的起点](../../README.md)使用 Django PATR 原命令和录制等待。W 作为已有登记路径的对照。T、B 保持关闭，TB 只在指定的对照实验中启用。已安装的主路径仍要写回，本轮没有实现 RAM 页所有权移交。

| 范围 | 具体改动与验证 |
| --- | --- |
| 应用采样 | [请求与预算](../../../evaluation/workloads/model_client.py)只维护实际使用的 EPCC Responses 路径。移除旧客户端和配置覆盖。Django PATR、TVCache 及 Ruff BPO 的首轮请求逐项相等。10 项日常测试和 7 项采样保护检查通过 |
| 后端与测试 | 删除 A-drop、只换 guest 内核、P/Z/Q 和已退出的矩阵开关。统一服务配置及构建身份。A/S/M/C 的常规和公平配置与整理前逐项相同，2 GiB guest 的四组 TOML 均可回读。旧 S 回执缺少 M 的分来源计数，保持分组验证。相关 72 项和 21 项子测试通过。受影响的 18 张交接结果表从原回执重新核对一致 |
| 嵌套宿主 | 删除旧论文矩阵、专用管道适配、全机调频、旧导出与汇总脚本。压实和固定页检查复用现有 Xarray 夹具及 P4 生命周期，已在隔离目录核对导入和依赖。保留 P1 共享身份与 P3 故障边界。Xarray 仅用于独立集成回归。历史命令可查 `9ff7608a` |
| VMM | 原 T 补丁在重新生成的 `memory.rs` 上有 3/8 段冲突。现由[同一生成器](../../../evaluation/setup/build_hf_zero.py)准备隔离副本再打补丁。私有文件匿名替换与 T 已确认丢弃都要求暂停后有足够的页表证据。普通匿名脏页仍保留正文。AgentENV 和 VMM 补丁均以 `--fuzz=0` 应用成功 |
| 导出与构建校验 | Rust 1.94.0，`x86_64-unknown-linux-musl`，离线 Cargo。6 项 VMM 单测通过，覆盖描述符边界、丢弃超时与重用、普通匿名脏页、私有文件旧脏位、无软件标记的写入和非连续 RAM。新旧构建输入摘要故意改错均被拒绝。旧安装继续校验 60 项锁定输入，具体规则见[构建说明](../../../evaluation/setup/README.md) |

上述检查按改动范围选取，和前文的回归有重合，不能相加。没有启动模型调用或虚拟机，没有变更物理机内核和在用安装。已清理旧论文运行日志与本轮仓库外的临时源码、编译目录和复算表。

## 未覆盖项与后续优化

- 本轮只检查现有构建和离线回执。未重新运行在线采样、实机回放或故障注入。旧矩阵的命令和 Python 导入路径不再兼容，当前命令见[评测入口](../../../evaluation/README.md)。
- 原计划中的旧链接保留原文。查现行文件请用路径对照，查已移除的历史材料需要本地保留相应 Git 历史。
- 新 VMM 已通过生成和定向检查。未从空目录重建完整服务，未实机运行整理后的嵌套压实检查，未验证新 VMM 上的应用恢复或性能。更换二进制时须新建批次。诊断模块按需[重新构建](../../../evaluation/setup/README.md)。
- 现有 T 仍依赖写回和 DAX 安装。下一阶段先用 Django 片段验证真实重读页的身份、父退出后的持有和回退，再按原计划决定何时扩展至 Ruff 及成本验证。

## 清理边界

清理前核对运行状态和引用，移除已结束批次的临时导出、废弃采样缓存与失效运行层。保留仍依赖的镜像、构建、工具环境、独立文件系统测量和外部复算回执。`idaxfs/results/maintenance` 属于其他用户，未清理。本次迁移的临时脚本和复算表已清理。仓库外保留整理前的源码、文档及小型数据备份，不含已删除的忽略目录和大型运行缓存。

## 历史子阶段精简

2026-12-19 · **清理通过。** 只保留影响判断的证据、复算与回归所需的历史输入。当时仅交付历史检索的探索与优化计划，后续结果见[第一轮验收](../../history-reuse/archive/ACCEPTANCE.md)。调整范围前曾对既有 Django 和 Ruff 回执做离线核对，临时分析代码、输出及解压副本均已删除。没有部署新优化、启动 VM 或测量性能。

### 退役清单

| 历史子项 | 处理及保留依据 |
| --- | --- |
| [父代修改页数排名](../../file-lifecycle/results/ACCEPTANCE.md) | 删除 `file_sizes.py`。前 4 与前 8 个文件都只有 3 个全部截断，大小不足以决定回收。逐页段仍供其他核账使用 |
| [封层后拆分文件组](../../version-reclamation/results/WRITES.md#长图复算) | 删除 `file_groups.py` 和仅验证该模型的专用测试 `test_file_groups.py`。与最近写相比少读 820 页，但要重排 434,070 页。保留同预算表、首次写、跨阶段共享的布局及迁移检查 |
| [静态非编译对照](../../post-fork-sharing/results/BRANCHES.md#相同轨迹与非编译对照) | 合并重复说明，删除 `CONTROLS.md` 和一次性输入枚举 `controls.py`。保留判题器、预置答案和继承读三个误判边界。七轨迹、未保存分支与写入者的诊断仍可复算 |
| [交接成本](../../handoff/results/MEASUREMENTS.md#复算和重放) | 删除独立的旧宿主路径说明，保留[请求拆分和锁的结论](../../handoff/results/MECHANISMS.md)。七张可再生成的时序、内存、逐点和 I/O 明细改存[摘要](../../handoff/results/derived.sha256) |
| [版本回收](../../version-reclamation/results/MEASUREMENTS.md#完整复算)及[原页诊断](../../page-cache-ownership/results/EXT4.md) | 逐候选、逐时点占用与 W 请求、连续段四张明细改存[回收摘要](../../version-reclamation/results/derived.sha256)和[原页摘要](../../page-cache-ownership/results/derived.sha256)。保留被后续阶段读取的回执、流游标和逐根表 |

[原计划](../../REFERENCES.md)与有独立验证用途的脚本保持原位。现有 W 路径未满足撤写条件，不足以否决独立的单页持有验证。尚无否决结论的实验与仍在维护的回归不作退役处理。

### 复核与清理边界

- 11 张明细共 280,560 字节，逐项比对原文件的 SHA-256。交接七张可从 `522a9b64` 取回。按各阶段原回执生成时，须使用对应的完整输入。W 的额外两张表可在仓库根用下列命令核验，`batch` 为原始 W 批次，`out` 为新导出目录。

~~~bash
dest="$PWD/improvements/page-cache-ownership/results"
/usr/bin/python3 -B -m improvements.page-cache-ownership.scripts.analyze "$batch" "$out"
(cd "$out" && sha256sum -c "$dest/derived.sha256")
~~~

- 先前没有提交到 Git 的被删文件保留一份仓库外的私有复算副本，位于 `/data/idax-reproduction.AjavH1Wr/`，仅所有者可读。`retired.tar.gz` 保存排名与拆分模型及其专用测试，`history.tar.gz` 保存四张未入库明细和静态输入检查。共占目录空间 24 KiB，解包路径相对于仓库根。仅在独立目录核查，勿覆盖活动工作树。保留原有私有回执与其他会话的工作。
- 通过 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/*/tests` 核对剩余 98 项回归。20 份原有计划和受保护文档的 SHA-256 均未变。布局、链接、入口与差异空白检查通过。未用新负载重新生成历史表。清理本次私有解压目录前检查挂载、打开文件与映射。没有本批虚机、快照、运行层、模型调用或新安装。

## 阶段合并

2026-12-21 · Codex · **整理通过，标准 KVM 阶段当时待执行。** 本次只整理历史资料并起草三份计划，不改变常规 C、实验构建、宿主内核或 GRUB。未执行性能测量、启动 VM 或生成新轨迹。

### 合并范围

原 `maintenance/results/ACCEPTANCE.md` 全文迁至本文件，保留整理前已有的本地补充。其余历史阶段按[问题索引](../../README.md)合并查阅。下表六份结果的正文、数据引用、复算步骤和限制随主题合并，原独立文件撤下。原有 59 份 Markdown 合并后为 53 份，另新增三份计划。

| 合并前的文档 | 合并后的核验位置 |
| --- | --- |
| `late-block-binding/results/HISTORY.md` | [写回基线与两代重读](../../late-block-binding/results/BASELINE.md#从第一次写入到两代自然重读) |
| `version-reclamation/results/DEVICE.md` | [跨根压实的设备条件](../../version-reclamation/results/COMPACTION.md#设备释放与顺序验证) |
| `history-reuse/archive/REWRITE.md` | [第一轮验收的截断重写证据](../../history-reuse/archive/ACCEPTANCE.md#截断重写与缓存页) |
| `history-reuse/archive/SEGMENTS.md` | [封层检索的等预算分段对照](../../history-reuse/archive/SEAL.md#文件顺序与盘块顺序的等预算比较) |
| `history-reuse/results/TIMING.md` | [写回前检索的事件时序和分母](../../history-reuse/results/SEARCH.md#首次写回前能知道什么) |
| `shale-comparison/results/REVIEW.md` | [同一验收中的三种 pmem 路径复核](../../shale-comparison/results/ACCEPTANCE.md#三种-pmem-路径的复核) |

### 核查和取舍

- 逐份对照合并前工作树，除章节标题、层级和链接外，六份并入材料的正文完整。原维护记录前缀逐字节一致。25 份既有计划及关联只读文档、[路径清单](../../plan_paths.json)与本轮开始时的 SHA-256 一致。`improvements/` 下原有 204 个非 Markdown 文件均未变。保留受保护计划的目录与仍被计划、回归或复算引用的脚本和证据。
- `evaluation/run.sh test` 通过 14 项，`evaluation/run.sh check` 核对四张图和两条应用片段。`/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/*/tests` 通过 160 项。Xarray 的[输入检查](../../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/plan.py)通过，另核对七条路径、17 段及 104 条实际工具动作。新计划的六段 Bash 只做语法检查。核对改动文档的本地锚点、`idaxfs/scripts/check_layout.py` 和 `git diff --check`。
- 本机只读检查确认两套启动文件和菜单仍在。原 `6.19.9+` 的纯上游来源未确认。Xarray 统一入口、自制计时模式与候选优化均留待新阶段。此次没有复跑旧实验或重新生成历史表。合并后只清理原维护记录的空目录，无本批遗留实例、挂载、快照、构建或私有导出。

## 标准 KVM 资料整理

2026-12-22 · **文档与离线核验通过，真实任务待执行。** 在提交 `9838113c49093d404f0b5776590e2a89e3d270f8` 固定前期 IDAX 代码、安装适配、冻结图及结果。这次整理没有启动 VM、重建镜像、采样或运行性能实验。

### 范围与判断

目的是确认现有小图是否支持进入真实 Agent 对照、整理仍然生效的优化，并让执行者能够找到对应证据。要求同构建、同输入、完整原始分母、可复算、无活动资源依赖，保留只读计划与仍使用的回归。

- [当前组合](../../standard-kvm/results/CURRENT.md)汇总 guest、Firecracker、存储和服务端实际生效的改动，区分常规 C、显式 wake 组合、回退与已撤回路径。保留历史 K 对照及原判据。按用户本轮要求以整体量级为主，双路恢复慢约 10% 可接受，不再用统一 5% 单项门槛判断是否制定下一阶段方案。
- 两批各五图、每图两臂，共 20 份回执全部核对构建、图摘要、镜像复用、零驻留、时间、读回、恢复和清理。IDAX 与上游合计用时为 19.889 / 20.307 秒、21.439 / 21.466 秒。仅支持小图整体耗时接近。左路顺读和连续覆盖较慢，随机写方向不一致，保留长尾与调查边界。上游断电语义未知。
- [下一阶段](../../agent-rollout/PLAN.md)只写测试文档，明确三题五图的命令、内存预算、时间边界、反馈与清理。真实图的墙钟、峰值和积分均未测量。若执行时构建或输入改变，先验证新条件再对照，不与旧批混算。

### 保留与清除

[阶段索引](../../README.md)按当前工作和回查用途分开。含只读计划的目录原位保留。共从活动树移出 68 份文件，合计 872,648 字节。删除前逐份比对 `9838113c`，该提交保留完整原件及复现上下文。

| 位置 | 移出内容 | 保留依据 |
| --- | --- | --- |
| [标准 KVM](../../standard-kvm/results/ACCEPTANCE.md#历史筛选资料) | 7 份已结束的筛选报告、5 份旧摘要清单、48 份中间或派生表 | 验收、代表原值、三轮基线、现行组合、回退与独立验证。保留复算器之间的依赖和回归 |
| [宿主接口历史对照](../../unpatched-host/results/MEASUREMENTS.md) | 逐 VMM、分波、保存和恢复 4 份展开表 | 组间配对、诊断、原值和复算方法。展开表可用 `git show 9838113c:improvements/unpatched-host/results/waves.csv` 等命令回查 |
| [Shale 机制](../../shale-comparison/results/MEASUREMENTS.md)和[历史检索](../../history-reuse/archive/SEAL.md) | 3 张 PNG 和 1 张 SVG | 来源表、算法和结论。重建图表的旧版对照也在首笔提交 |

本机另清理 `standard-kvm-{cold,window,base,holes,placement,handoff-placement}` 六份已淘汰候选安装。清理前逐个核验构建清单、制品哈希、目录所有者、引用、硬链接、挂载、活动文件及映射。按已分配文件块合计约 2.13 GiB。保留 wake 依赖链、上游、宿主回退、固定镜像及私有复算输入。历史报告中的「保留安装」反映当时状态，复查上述分支需按[构建说明](../../../evaluation/setup/README.md)重建。核对已知标准 KVM 批次没有遗留运行层、准备缓存或打开映射。未触碰全局缓存和无关任务。

### 离线验证

- `evaluation/run.sh test` 通过 17 项，`evaluation/run.sh check` 核对五图和四片段。执行下列离线回归，排除已在统一入口运行的两份测试，387 项通过。
- 从上一批私有回执用[原复算器](../../standard-kvm/results/lifecycle/recompute.py)重建七张表并逐字节核对。另按原结果摘要关联分开制备批的十项内存记录。公开表复算见[离线命令](../../standard-kvm/results/CURRENT.md#复算)。只读取历史回执，不调用真实回放。
- 核对已有 33 份计划及关联只读文件、新方案摘要、内容发布检查、布局、链接和文档命令语法。历史补丁的上下文空格和四份已锁定 Python 输入的文件末空行沿用原字节，整理提交单独检查空白。仓外临时检查副本在核对后释放。

~~~bash
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider \
    improvements/*/tests evaluation/workloads/tests evaluation/checkpoint/tests \
    --ignore=evaluation/workloads/tests/test_entrypoint.py \
    --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
~~~

## 历史明细与换核记录精简

2026-12-22 · Codex · 以 `b6b229e6` 为整理前对照。**数据清理与离线复核通过。** 不改变运行策略、构建、回放输入和[真实任务方案](../../agent-rollout/PLAN.md)。本次没有性能测量。

### 范围和取舍

目标是让当前验收、关键对照和失败原因能直接查到，避免过期计时与交付清单混入新结论。四个阶段共移除 43 张历史明细表、4 份过期校验清单、4 份一次性报告。`improvements/` 的受版本管理文件由 362 份减至 311 份。原路径可在[历史提交](../../REFERENCES.md)核查。本次数据整理保留了当时的计划文件，后续清理见[旧计划验收](#已结束阶段的计划清理)。

| 阶段 | 直接保留 | 离线复核 |
| --- | --- | --- |
| [标准 KVM](../../standard-kvm/results/ACCEPTANCE.md) | K 基线、三组比较、候选退化与未过项、父 VM 和恢复冻结证据 | 从换核前冻结副本核对 K 的 8 张表，从同机两批回执重建换核后 15 张表，当前恢复与冻结重建 7 张表 |
| [宿主接口](../../unpatched-host/results/MEASUREMENTS.md#从私有回执复算) | 构建摘要、宿主能力、24 个正式单元与成对统计 | 16 张表与 `9838113c` 逐字节相同 |
| [文件生命周期](../../file-lifecycle/results/MEASUREMENTS.md) | 图、布局、设备、跨阶段用到的写入与共享输入 | 首轮 2 张和第二阶段 11 张表与原交付相同 |
| [版本回收](../../version-reclamation/results/MEASUREMENTS.md#完整复算) | 正反序原值、配对差值、释放与迁移核对 | 14 张表逐字节相同，另 2 张表通过既有 SHA-256 核验 |

### 验证与边界

- `evaluation/run.sh test` 通过 17 项，`evaluation/run.sh check` 核对五图和四片段。按上节命令另验 387 项离线回归。检查阶段入口、计划与关联文件摘要、文档链接及命令语法。
- 按[公开复算命令](../../standard-kvm/results/CURRENT.md#复算)核对两批五图的时间、峰值与内存积分。结果与整理前一致。尚无当前组合的真实任务计时，冷启动慢样本保持原值。
- 只在仓外专用目录还原和比对，检查后清除临时副本。未启动 VM、请求模型、创建快照或更改挂载。保留私有回执、原始输入和现行回归夹具。其余旧数据涉及跨阶段引用或回归分母，待调用方退役后再复查。

## 已结束阶段的计划清理

2026-12-22 · Codex · 对照 `08c506f9`。**七个阶段的清理和离线复核通过。** 本次未启动 VM、采样或做性能实验。

- **范围与标准**　从 `improvements/` 移除七个已结束阶段的 12 份旧计划，受版本管理文件从 311 份减至 299 份。保留当前真实任务方案、尚未实施的延迟块绑定计划及两份锁定的 README 计划。检查前后共核对 32 份计划和关联文件，移除的 12 份与[历史提交](../../REFERENCES.md#已结束的计划)原文一致，其余 20 份未变。仓库清单中的 14 份锁定计划全部通过校验。
- **运行影响**　原标准 KVM 基线把当时三份阶段计划列为冻结输入。现在只从原批次补读工作树中已移除的这三份文档，仍核对原锁和文件摘要。当前图和脚本缺失仍会报错。[新增回归](../../standard-kvm/tests/test_after.py)覆盖在库文件变化、冻结副本变化和缺图。没有修改宿主、guest、构建或计时路径。
- **验证**　按[输入核验](../../standard-kvm/results/MEASUREMENTS.md#私有批次)检查 221 项输入，仍得到 wake 构建 `83b89b9a993d`、RAM 下层 buffered 和 guest expedited。移除计划后，换核对照 15 张表和当前恢复冻结 7 张表与清理前复算结果逐字节一致。统一入口 17 项、其余离线回归 388 项通过。五图四片段的检查输出与清理前相同。文档链接、变更涉及的章节锚点、命令语法和发布内容检查通过。
- **边界与清理**　清除本批仓外临时目录、复算输出和检查副本，保留原始私有批次。若原批次冻结输入缺失，须按原锁恢复对应文件后重试。真实任务的时延和内存仍待[下一阶段](../../agent-rollout/PLAN.md)测量。
