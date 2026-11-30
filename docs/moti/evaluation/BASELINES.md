# Baseline 选择与比较边界

建议采用“同栈机制对照 + 外部系统对照”。前者给出因果解释，后者检查实际竞争力。所有标签都是论文建议命名，不代表目前已有同名运行参数。

## 1. 必测的四个主配置

| 标签 | 配置 | 回答的问题 | 当前状态 |
| --- | --- | --- | --- |
| O：OverlayBD | 普通 ext4 / virtio-blk / ublk，分层块后端及其 checkpoint | 相对现有块路径的总体收益 | 已有 `overlaybd` 入口；使用 durable baseline 二进制 |
| NB：Native-block | 使用 IDAX 相同 native 持久后端、封层与同步，只使用普通 guest 文件缓存，不安装 IDAX 来源映射 | 收益来自共享映射，还是后端封层、提交和控制流程优化？ | **需要增加并验证**；不能仅用旧 O 代替 |
| B：Base-DAX | 与 IDAX 同一后端、设备、布局和控制器，只允许初始基础来源页共享；checkpoint 新数据走普通缓存 | 只共享基础镜像已经能做到多少？ | **需要增加并验证** |
| I：IDAX | 基础层与 checkpoint 新封存来源均可共享，当前选定优化组合 | 完整方案 | P5 验收后冻结；当前候选入口是 `c1`，不直接以易变别名作为论文版本 |

主图建议保留四列。若 NB 与 O 在相关指标上重合，正文仍至少报告一次四方结果及差异范围，其他图再精简。消融称 NB/B/I，不能把本地 B 称作原始 TrEnv-X。

### 为什么需要 Native-block

现有测试的 O 载入 `uvm-ublk-daemon`，native 载入 `idax-overlaybd`。虽然共同使用 OverlayBD 体系，checkpoint 发布和控制路径并非天然完全相同。最新优化又包含通用的 RAM 文件传输、空闲页报告、异步写回和后端同步分组。[当前运行器](../../incremental-dax/performance/scripts/demand_fanout.py)、[分支流程](../../incremental-dax/performance/scripts/demand_branch.py)、[优化记录](../../incremental-dax/improvement/20261129-checkpoint-latency/STEP.md)

NB 需要让普通块 I/O 连接同一 native 服务，关闭共享设备/清单及交接，保留完整文件持久化和 VM 保存恢复。NB/B/I 使用相同版本的通用优化；O 在可兼容的范围内也使用相同优化。无法移植的差异明确列出。NB 的设置不能通过“保持 IDAX 但故意让它查询失败”模拟，否则会加入不必要慢路径。

### Base-DAX 的正确实现

B 的共享资格按**来源身份**判定：允许基础层来源集合，拒绝后来新增的封存来源。父文件修改后，仍来自基础层的未改页可继续共享；新版本页用普通 folio。不能按文件路径、创建时间或“文件是否原来存在”整体分类。

必须继续处理写失效、inode 代次、截断/删除、洞和混合来源更新；不能简单关闭 checkpoint 清单发布，否则可能把旧基础内容误映射到新版本。新的 extent 即使不共享，也必须明确屏蔽旧记录。恢复与 fanout 同样只能交接合格基础页。

验收场景：A 的三页文件在 B/C 两代分别修改不同页；四 VM 恢复后，基础未改页 PFN 相同，新改页内容正确且不经 IDAX 共享；再次写入不影响父/兄弟，旧切点读回正确。另测新文件、大文件跨阈值增长、训练小文件、truncate 和 inode 重用。[现有语义测试](../../incremental-dax/docs/TESTING.md)

B 不应执行只有增量映射才需要的来源预建。为了进一步定位成本，可另做一个“保留增量元数据、禁止正文映射”的诊断配置，但不把故意保留冗余工作的配置当作主 B。

## 2. 外部系统的取舍

| 对象 | 决策 | 如何比较 | 不可直接等同的部分 |
| --- | --- | --- | --- |
| AgentENV | 保留一个部署级对照，优先重放现有三任务；不必复制全部机制矩阵 | 自托管服务，完整 start / snapshot / restore / tool / cleanup | Firecracker、服务框架和回收策略不同于测试 QEMU；O 是块路径实验，不是 AgentENV 完整平台 |
| 原始基础 DAX TrEnv-X | 必做小规模部署交叉检查 | 只启用原始 base-pmem + 私有 block upper；配对相同任务和 CPU/RAM | 不代表增量共享；Cloud Hypervisor 与 QEMU 的差异单列 |
| motivation 中的多层 TrEnv-X 扩展 | 保留为历史原型/共享机会参照 | 在动作边界仅继承文件状态的共同子集使用 | 会归档 upper、重建 staging VM，并单独恢复 tmpfs；不是完整进程快照，构建开销必须计入 |
| DeltaBox | **最高优先级外部研究系统** | 从官方 AE 起步，在相同代码任务 / controller 事件上比较；分别测热分支、冷恢复与耐久完成 | 进程树分支与完整 VM 分支隔离粒度不同；异步 dump 的 request-return 不等于 durable checkpoint |
| virtiofs DAX + 私有可写层 | **必须完成可行性审计；可运行时纳入共享文件路径对照** | 固定支持 DAX 的 guest/QEMU/daemon 组合；共用不可变 host inode，明确每分支 upper 和版本切换方案 | 普通 virtiofs `cache=always` 不等于 DAX；普通共享可写目录不提供分支隔离；OverlayFS 层叠后是否仍走 DAX 必须实证 |
| TClone | 优先补充的机制竞争者；有可用 artifact 时做共享/回收子集 | 比较版本化 page-cache CoW 与来源 DAX，重点是重读、写入、深历史 | 容器工作空间与独立 VM 不同；不能以更低的容器固定成本替代文件共享结论 |
| KSM / 合法 snapshot RAM CoW | RAM CoW 是主 baseline 必须保留的能力；KSM 做额外敏感性 | 对 O/NB 单独启用 KSM，报告扫描 CPU、合并等待、写破坏与短寿命结果 | 不把昂贵扫描全部移到计时外；没有 KSM 不代表原始快照页完全不共享 |
| TVCache | controller 维度，**不是替代文件系统 baseline** | 相同缓存策略分别接 O/NB/B/I，控制事件后再比较后端 | 复用工具结果会减少执行动作数，不能算作 DAX 的收益 |
| AgileLog / RASK | 方法与图表结构参考，不直接部署为 baseline | 借鉴规模、干扰、元数据成本和消融设计 | 共享日志 / 内存索引不提供可替换的 POSIX sandbox 文件系统 |

本地语义依据：[baseline 索引](../baselines/README.md)、[AgentENV](../baselines/agentenv.md)、[TrEnv-X](../baselines/trenvx.md)。外部依据：[DeltaBox v3](https://arxiv.org/html/2605.22781v3)、[官方 AE](https://github.com/delta-box/delta-box-ae)、[virtiofs 设计](https://virtio-fs.gitlab.io/design.html)、[TClone §4.3](https://arxiv.org/html/2605.17320v1#S4.SS3)。

CPC、Satori、DADI 也需要在相关工作中讨论。先完成全文/代码/适配审计再决定是否运行；“尚未验证支持”不能写成“不支持”。不为堆 baseline 数量移植一整套不相容平台。[已有文献调研](../literature/2026-10-28-incremental-dax-survey.md)

## 3. DeltaBox 的具体落地方式

已核实 [DeltaBox AE 仓库](https://github.com/delta-box/delta-box-ae)存在运行时、内核和复现入口。其 2026-11-19 状态说明已发布 v3 镜像，v4 boot layer 尚未发布；因此先核对可下载的 v3 依赖和源码版本，不照抄依赖待发布镜像的命令。`deltabox-lite` 不能代替论文 microVM/DeltaFS/DeltaCR 实现。

建立两张表：

1. **同等任务结果的系统表。** 选双方支持的 shell / managed process-tree 工作流，固定可见文件、进程状态契约及后缀；报告完整作业的内存、墙钟、成功率、隔离粒度和每分支资源配额。允许 DeltaBox 使用原有热模板和进程 CoW，并计入其 holder / pool / dump。
2. **完成边界明确的生命周期表。** 每方分别列逻辑切点可用、热 child 可运行、耐久状态完成、释放热模板后恢复、恢复后第一条工具完成。若某边界没有等价实现，标 N/A 并解释，而非把一方改成其不支持的语义。

相同物理主机上测量；不把论文给出的 1.86 ms 热恢复与当前 IDAX 的“持久保存 + 三 child 完整恢复”相除。异步完成后仍可能有资源工作，纳入墙钟和 GiB·s。外部系统的安全边界单列，不人为将多个 IDAX VM 塞进一个 VM 后仍声称保持相同隔离，也不要求 DeltaBox 的进程 fork 支付无关的完整 VM 克隆成本。

## 4. 公平性合约

每批写入可机读 manifest，至少固定下面各项。

| 维度 | 主实验约束 |
| --- | --- |
| 输入与布局 | O/NB/B/I 使用相同 ext4 文件内容、inode 布局、工具命令和前缀；训练聚集布局之外，补原布局对照。外部系统允许其原生 FS，报告差异 |
| 持久语义 | 明确 fsync、FLUSH/FUA、文件/目录同步及 checkpoint ACK 的含义；块 backend 的真实 FD 标志单独核验 |
| 完整状态 | shell 环境、cwd、打开文件、mmap、匿名内存、后台任务、设备状态按 workload 合约匹配；FS-only 与 full-state 分开 |
| CPU / RAM | 同任务同 vCPU 和 RAM；隔离控制、后端和观察器；共同控制 CPU 上限与 NUMA 放置 |
| 缓存与回收 | 自然缓存为应用主设置；同等 free-page reporting、balloon/DAMON 策略；不只给一方清 guest cache |
| 快照与 CoW | 允许 baseline 原生 reflink、脏页增量、RAM CoW 和 lazy restore；先测其已有共享，再计算 IDAX 净增益 |
| I/O | 本地预存数据与网络获取分开；Direct I/O 和 buffered 是标明的配置，选定版本适合的强配置，另给敏感性 |
| 优化信息 | 在线方案只能使用过去或独立训练信息；未来 suffix 不得用于主实验的预热/布局。离线 oracle 单列 |
| 资源归属 | 共享来源、快照、模板池、daemon、controller、内核及后台工作均计入；不把准备从前台移走后从资源成本中删除 |
| 冷热设置 | 同时记录 host 正文、guest 文件缓存、PTE/EPT 状态；“恢复一个新 VM”和“热正文重建 guest 映射”不是同一初态 |

采用 baseline 的有效优化不是给予额外优势，而是避免比较一个刻意弱化的系统。主结果选取配置的规则在测量前冻结；不可每个指标挑不同赢家再拼成虚构的 baseline。

## 5. 可行性审计的交付与停止条件

每个新增 baseline 交付：精确 revision / 补丁、构建记录、支持语义表、一个正确性 smoke、一个单实例和一个多分支 pilot、资源归属说明、未实现项。初次移植建议按一个工程周估算，不把该预算当作自动排除强竞争者的理由。

若 virtiofs DAX 或 TClone 无法在选定栈运行，保留复现过程和具体不兼容项，正文用同栈 B/NB 及可运行的基础 pmem 对照回答机制问题，并明确外部比较缺口。若 DeltaBox 共同比较子集可运行，则必须完成，不能只以语义不同将它排除。
