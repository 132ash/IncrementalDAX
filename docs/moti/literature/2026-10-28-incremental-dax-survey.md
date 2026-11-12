# Incremental DAX 文献调研与后续阅读建议

调研日期：2026-10-28，Asia/Shanghai。范围是 agentic RL 的环境执行与文件状态复用，兼顾 serverless、虚拟化、文件系统和快照研究。本次补充 22 项阅读候选，并重新定位已关注的 8 项工作；其中 TVCache、BPO、RollArt 已在仓库动机文档出现，不算全新发现。

最值得立即补读的是 **TClone、CPC、DADI、SPROUT**：前两篇直接涉及文件页共享，DADI 提供非常接近的早期设计方向，SPROUT 提供与你的增量 OverlayBD 文件系统高度匹配的 rollout 场景。Satori、TVCache、SnapShare 紧随其后。

本报告以作者论文、官方会议页面、作者机构页面和官方项目为证据。重点论文核对了相关全文章节，但没有复现其实现；“未核实”不等于“不支持”。arXiv 工作在未核实录用时均标为预印本。搜索覆盖不等于对截至当日所有论文的穷尽检索，搜索引擎抓取日期也不作为论文发表日期。

项目判断依据是当前工作区的 [实现说明](../../incremental-dax/docs/ARCHITECTURE.md)、[研究动机](../moti/moti.md)、[第 07 轮结果](../../incremental-dax/docs/ARCHITECTURE.md)、[冷热路径口径](../../incremental-dax/docs/ARCHITECTURE.md)，以及更新的 [第 08 轮实现](../../incremental-dax/docs/ARCHITECTURE.md)和[缓存说明](../../incremental-dax/docs/ARCHITECTURE.md)。本次只新增调研材料，没有运行性能实验。

你当前的研究对象可以表述为：**面向有状态 rollout 的增量文件系统，在 checkpoint 时将运行中产生的文件修改封为不可变层，维持文件页的来源身份，使多个隔离 VM 在后续访问中共享同一宿主物理页，同时支持页级私有写入和持续分叉。** 当前组合是 ext4 前端、分层存储核心与定制 DAX 设备；DAX 不要求真实持久内存硬件。

需要保持以下边界：

- 共享按“层身份＋偏移”建立；独立产生但字节相同的数据不会因此自动合并。
- 共享 DAX 内容不建立普通 guest 文件 page cache，但宿主 backing、guest 元数据、页表、私有 folio 和索引仍占内存。
- 第 07 轮仍将私有页保留至 checkpoint；第 08 轮已实现普通私有页的预算、写回、淘汰与重载，mmap 用过的页仍保留至 checkpoint。不能把旧文档的限制当成全部当前状态，也不能把第 08 轮实现直接当成已完成所有规模化评测。
- 第 07 轮“冷读”清除了 guest 文件缓存，来源和映射元数据可以保持热态；这不等于宿主冷盘或远程对象冷启动。
- 现有固定轨迹实验没有训练 RL policy。文件内容物理内存下降、工具执行提速和端到端 RL 训练提速需要分别证明。

以下 P0 表示会直接影响论文定位或主要实验，应先读；P1 表示对实现与评测有直接帮助；P2 表示用于拓展或持续追踪。优先级是本报告基于项目的判断。

| 优先级 | 工作与发表信息 | 为什么值得读 | 证据与重点 |
| --- | --- | --- | --- |
| P0 | **TClone: Low-Latency Forking of Live GUI Environments for Computer-Use Agents**，Yutong Huang 等，2026-05-17，预印本 | 实际处理分支后的文件页缓存共享，是最接近的机制竞争路线之一 | [全文](https://arxiv.org/html/2605.17320v1)，重点 §4.2–4.3、§5；已核对相关章节 |
| P0 | **CPC: Coordinated Page Cache for Serverless Computing**，Keun Soo Lim 等，PACT 2025 | 将镜像文件去重信息用于运行时跨 microVM／hypervisor 缓存去重 | [作者机构摘要与书目信息](https://yonsei.elsevierpure.com/en/publications/cpc-coordinated-page-cache-for-serverless-computing/)，DOI 10.1109/PACT65351.2025.00019；全文未取得 |
| P0 | **DADI: Block-Level Image Service for Agile and Elastic Application Deployment**，Huiba Li 等，USENIX ATC 2020 | §6 已提出共享块池与 DAX，必须在创新点叙述中承认这条先行思路 | [论文](https://www.usenix.org/system/files/atc20-li-huiba.pdf)，重点 §6；已核对 |
| P0 | **SPROUT: Scaling Agentic Reinforcement Learning for Long-Horizon Software Engineering**，Mengyang Liu 等，2026-10-09，预印本 | 逐 assistant turn 保存增量 OverlayBD 文件系统层，从中间状态恢复和分支，是新增的强 workload 候选 | [全文](https://arxiv.org/html/2610.14405v1)，重点 §3.3、§3.5、§4；已核对相关章节 |
| P0 | **Satori: Enlightened Page Sharing**，Grzegorz Miłoś 等，USENIX ATC 2009 | 利用 guest／块设备语义及时发现 page-cache 共享机会，挑战“无需扫描即可共享”这一宽泛新颖性表述 | [全文](https://www.usenix.org/legacy/event/usenix09/tech/full_papers/milos/milos_html/index.html)；已核对机制说明 |
| P0 | **TVCACHE: A Stateful Tool-Value Cache for Post-Training LLM Agents**，Abhishek Vijaya Kumar 等，2026-02-11，预印本 | 工具调用前缀匹配与 sandbox fork，可为文件系统提供外生分叉策略 | [全文](https://arxiv.org/html/2602.10986v1)，重点 §3、§4.6、Appendix E；[官方代码](https://github.com/TVCache/TVCache) |
| P0 | **SnapShare: Isolation-Preserving Deduplication for Serverless Snapshots**，Leonid Kondrashov 等，2026-10-09，预印本 | 将共享资格、快照布局和工作集获取联合设计，补全共享域及跨节点缓存视角 | [全文](https://arxiv.org/html/2610.13318v1)，重点 §2.3、§3、§4；已核对相关章节 |

这七项工作的具体阅读问题如下。

1. **TClone：重点比较“封层后的文件页身份”与“缓存页如何跟随版本”。** 它采用 lazy page-cache CoW：新分支有私有缓存，也可访问封存共享缓存层；再次分叉可共享修改后的状态。准入共享缓存时还核对 underlying extent 是否仍共享。你的路线通过不可变 backing 和 DAX 共享，需对比回收后重读、长历史查询、mmap 一致性与元数据成本。它使用容器工作空间，隔离边界与 microVM 不同；不能把容器与 VM 的总内存差直接归于文件系统。[TClone §4.3](https://arxiv.org/html/2605.17320v1#S4.SS3)

2. **CPC：确认共享范围能否延伸到运行中新写入的历史。** 官方摘要说明先处理函数镜像中的相同文件，再用该信息减少 VM 与 hypervisor 缓存重复。必须拿到全文才能判定它对 writable file、checkpoint 后新层、mmap、回收和失效的处理。本次不将这些未核实项写成 CPC 的已知缺陷。建议把它列为最高优先级全文获取项。[CPC 官方机构记录](https://yonsei.elsevierpure.com/en/publications/cpc-coordinated-page-cache-for-serverless-computing/)

3. **DADI：准确区分早期提议与完成的系统。** §6 指出不同虚拟块设备会使同一共享层内容失去 page-cache 共享，并提出以宿主页缓存支撑共享块池、上层用 DAX 避免双重缓存。该段是讨论和未来工作，不是完整的运行中 checkpoint-DAX 交接实现。因此，“共享块池＋DAX”不宜作为唯一新意；你应证明原 upper 文件封层、增量映射、父实例 fd/VMA 连续性和恢复协议带来的贡献。[DADI §6](https://www.usenix.org/system/files/atc20-li-huiba.pdf)

4. **SPROUT：优先作为新的场景锚点。** §3.3 明确使用增量 OverlayBD 层；工具同步执行且禁止后台进程，turn 结束时的持久状态位于磁盘，恢复时启动新 microVM。建议复用其分支决策与环境状态，比较 block、base-only DAX、incremental DAX。论文算法收益不能归因给你的存储机制；本次未核实可复现的官方 artifact。[SPROUT §3.3](https://arxiv.org/html/2610.14405v1#S3.SS3)

5. **Satori：回答为什么不直接共享 guest page cache。** 它通过共享感知块设备及时发现缓存页共享，并设计共享收益与解除共享时的内存偿还机制。你的实验可以比较身份建立成本、首次访问、解除共享写入，以及内存压力下的回收。读取这篇能帮助把“共享如何被发现”和“共享之后如何管理”拆成两个问题。[Satori](https://www.usenix.org/legacy/event/usenix09/tech/full_papers/milos/milos_html/index.html)

6. **TVCache：既是互补 controller，也是需要谨慎复用的 baseline。** 它用工具历史匹配复用状态，并支持预先和按需 fork。Terminal-Bench 实现使用 Docker commit 加环境变量、工作目录恢复；这不等于任意进程状态的完整快照。公开仓库提供视频任务训练例子，不能默认全部论文后端均可直接复现。建议记录 prefix 命中、fork 点、child 同时存活时间及其 first-touch 文件页。[TVCache 正文与 Appendix E](https://arxiv.org/html/2602.10986v1)、[代码](https://github.com/TVCache/TVCache)

7. **SnapShare：把“能共享”与“允许共享”分开。** 它只跨域共享与 provider-approved 来源整页匹配的内容，其他内容保持私有，并独立决定工作集预取。对你最有用的推论是：同一任务后代的祖先层共享、不同任务的基础镜像共享，应有明确范围；已被授权共享的层身份可以直接复用，但“字节相同”本身不是跨租户共享许可。它研究快照管理，不能直接视为可替换的 writable filesystem。[SnapShare §2.3–3](https://arxiv.org/html/2610.13318v1)

下一组建议按当前工程问题选择阅读，不必全部作为主要 baseline。

| 优先级 | 工作、发表信息与原始来源 | 可借鉴的机制／评测 | 对本项目的具体用途与边界 |
| --- | --- | --- | --- |
| P1 | [**Memory Deduplication for Serverless Computing with Medes**](https://utns.cs.utexas.edu/projects/medes/)，EuroSys 2022 | 在 warm/cold 之间加入更节省内存、可恢复的 dedup 状态，并管理其保留策略 | 思考 LLM 等待期及长 epoch 的保留／回收策略；主要对象是 sandbox 内存状态，不是增量 DAX 文件视图。已核对官方摘要 |
| P1 | [**FaaSnap: FaaS Made Fast Using Snapshot-based VMs**](https://www.sysnet.ucsd.edu/~voelker/pubs/faasnap-eurosys22.pdf)，EuroSys 2022 | working-set 文件、分区映射、并发分页 | 对应 A13/PENDING/READY 与有限预算预热；区分恢复就绪时间、首次工具完成时间和后台工作。已核对论文摘要 |
| P1 | [**Benchmarking, Analysis, and Optimization of Serverless Function Snapshots（REAP）**](https://arxiv.org/abs/2101.09355)，ASPLOS 2021 | 记录访问工作集，再组织紧凑预取 | 对比当前按 payload 偏移预热与按访问概率预热；需要计入 profiling 成本，不能只测熟悉工作集。已核对摘要及作者论文检索内容 |
| P1 | [**Taming Serverless Cold Starts Through OS Co-Design（Spice）**](https://arxiv.org/abs/2509.14292)，2025-09-17，预印本 | 为状态恢复和内存映射设计 OS 接口，降低一般接口的恢复成本 | 检查 checkpoint/restore 的控制、映射、缺页开销；不要预设存储介质始终是主要瓶颈。已核对摘要，本次未确认正式录用 |
| P1 | [**NOVA-Fortis: A Fault-Tolerant Non-Volatile Main Memory File System**](https://cseweb.ucsd.edu/users/swanson/papers/SOSP2017-NOVAFortis.pdf)，SOSP 2017 | DAX 文件系统的一致快照和可靠性，讨论直接 mmap 写入的特殊约束 | 对照快照语义、mmap 写入与快照边界；其 NVMM 持久化模型不同于宿主普通文件 backing，不能照搬持久化假设。已查看原文 |
| P1 | [**CUA-Sandbox: Efficient Environments for Computer-Use Agent Reinforcement Learning**](https://arxiv.org/html/2609.32750v1)，2026-09-26，预印本 | 共享 runtime 与私有 state capsule 分离，通过资源契约、generation 和生命周期操作协调 | 用于比较“文件层共享”与“运行时复用”还能消除哪些不同开销。依赖资源适配及私有 fallback，不能直接等同任意 microVM 的透明隔离。已核对 §3 和 Appendix D |
| P1 | [**RollArt: Disaggregated Multi-Task Agentic RL Training at Scale**](https://www.usenix.org/conference/osdi26/presentation/gao)，OSDI 2026 | 将 generation、环境执行、reward 等阶段拆分，处理慢环境和异构资源 | 为环境时间是否进入训练关键路径提供评测框架；不能把异步调度收益等同文件 I/O 收益。已核对会议摘要；仓库已提及 |

以下是 P2 持续关注项。它们有助于扩展论文讨论，但当前不应挤占前三类核心问题：增量物理共享、映射一致性、真实环境分支。

| 工作与原始来源 | 关注理由 | 证据边界 |
| --- | --- | --- |
| [**Branching Policy Optimization: Sandbox-Native Language Agent Reinforcement Learning**](https://arxiv.org/abs/2607.14171)，2026-07-15，预印本 | 高熵 action 点的 snapshot/fork，可提供第二种算法侧分叉策略 | 已核对摘要；仓库已有分析。需要额外核实历史状态保存方式、并行 child 数及 compute matching，不能用生成轨迹总数代替同时存活实例数 |
| [**ProRL Agent: Rollout-as-a-Service for RL Training of Multi-Turn LLM Agents**](https://arxiv.org/abs/2603.18815)，2026-03-19，预印本 | rollout 生命周期 API、可扩展环境服务，可作为接入和采集 trace 的候选 | 已核对摘要；提供环境服务不意味着已支持中途 VM fork |
| [**ThunderSyncRL: Lossless Acceleration of Agentic Reinforcement Learning**](https://arxiv.org/abs/2610.05935)，2026-10-05，预印本 | 更早进行梯度计算，与工具执行重叠，影响环境提速对整体训练的贡献 | 已核对摘要；不是存储共享机制，适合讨论调度互补性 |
| [**Sabre: Hardware-Accelerated Snapshot Compression for Serverless MicroVMs**](https://www.usenix.org/conference/osdi24/presentation/lazarev)，OSDI 2024 | 硬件压缩与快照预取，补充 AgentZip 的历史背景和 compressed layer 准备成本 | 已核对会议摘要；硬件条件与当前系统不同，压缩节省不能与共享节省简单相加 |
| [**No Provisioned Concurrency: Fast RDMA-codesigned Remote Fork for Serverless Computing（MITOSIS）**](https://www.usenix.org/conference/osdi23/presentation/wei-rdma)，OSDI 2023 | 跨机器快速派生与部分状态传输 | 已核对会议摘要；适合跨节点扩展，远程读取不会自动获得单机同一物理页共享 |
| [**Aquifer: Hierarchical Memory Pooling with CXL and RDMA for MicroVM Snapshots**](https://arxiv.org/abs/2606.24079)，2026-06-23，预印本 | 按热度将快照放到 CXL/RDMA 分层池 | 已核对摘要；评测使用模拟硬件，服务路径包含复制，应与直接共享映射区分 |
| **FaaSlim: Partial Caching of Snapshot-based VMs for Serverless Computing**，ICS 2026；[作者实验室](https://cssl.unist.ac.kr/publications.html)，[出版 DOI](https://doi.org/10.1145/3797905.3800545) | 主题直接对应“只保留部分可恢复工作集”，值得补全文 | 本次仅核实作者／会议及公开作者简介，出版页访问失败；未核实选择策略或性能数字 |
| [**DAXFS: A Lock-Free Shared Filesystem for CXL Disaggregated Memory**](https://arxiv.org/abs/2604.01620)，2026-04-02，预印本 | 共享 DAX 内存上的并发写与合作缓存回收 | 仅核对摘要；多主机正确性测试用模拟 CXL，性能包括单机 DRAM-backed DAX，尚不能替代实际多主机 rollout 证据 |

另外，应把 **virtiofs DAX** 纳入工程对照讨论。官方设计文档描述通过 DAX window 映射宿主文件内容的路线；它可以帮助回答“为什么需要定制块视图＋DAX 设备”。需要比较的是分支隔离、动态版本切换、共享身份和元数据路径。这里引用的是[官方设计文档](https://virtio-fs.gitlab.io/design.html)，不是学术论文；具体可运行的 DAX 功能取决于选用版本，应在复现实验时核实。

对你已经关注的八项工作，建议调整为以下阅读目的，而不是再次泛读摘要。

| 已关注工作 | 后续要抓住的问题 | 与 Incremental DAX 的关系 |
| --- | --- | --- |
| [DeltaBox](https://arxiv.org/abs/2605.22781)，2026-05，v2 更新于 06-08 | DeltaFS 的运行中封层／切换，与 DeltaCR 的进程恢复如何协调 | 最接近的 checkpoint 系统竞争者之一；需要分离 FS-only checkpoint 与 full-state C/R 的语义和计时 |
| [Crab](https://arxiv.org/abs/2604.28138)，2026-04 | 如何按 turn 副作用决定 checkpoint 粒度、利用模型等待期 | 属于 checkpoint 策略与调度，适合放在你的机制上层；更少 checkpoint 也会改变历史内容被提升为共享层的时机 |
| [AgentENV 官方项目](https://github.com/kvcache-ai/AgentENV) | 内存快照共享、文件块访问、回收和暂停／恢复分别贡献什么 | 区分官方系统和仓库修改版；“宿主缓存可共享”不等于所有 guest 文件页已统一共享 |
| [AgentZip](https://arxiv.org/abs/2609.11294)，2026-09 | template-relative／cross-sandbox 压缩覆盖哪些页，恢复成本何时支付 | 与文件页来源共享可互补；应先对字节类别去重归因，再计算额外压缩收益 |
| [RunD](https://www.usenix.org/conference/atc22/presentation/li-zijun-rund)，ATC 2022 | host/guest/rootfs 全栈开销与高并发启动 | 基础运行时与密度基线；不能只看文件内容内存而忽略每 VM 固定成本 |
| [TrEnv-X](https://arxiv.org/abs/2509.09525)，v2 2026-03 | 论文版涵盖不同函数／节点、模板与 microVM 扩展；本地实验只用了其中部分路径 | 不宜把整个论文概括成“仅静态 base-DAX”。比较时明确本文实现版本、配置及增量 DAX 扩展 |
| [VenusRL](https://arxiv.org/html/2610.03286v1)，2026-10 | §5.2 以 template 和 guest-memory offset 定义 group page pool，按需填充和 CoW | 它已经使用身份而非内容扫描建立共享。你的差异需落在不断新增的文件历史及重读路径，不能笼统声称“首个免扫描共享” |
| [DSec](https://arxiv.org/html/2609.22978v1)，2026-09 | 真实 image fanout、DAX 固定元数据、回收与按需加载 | 同时提供支持证据与收益边界；需要把 deployment fanout、同时驻留数和 checkpoint-child fanout 分开 |

DSec 尤其值得重新读 §4.4 和 §5.2。它报告的任务内 image fanout：microVM 中位数为 1、p90 为 3，container 中位数为 3、p90 为 28。这是其生产观测，不能外推为全部 agentic RL 的分布，更不能解释成每个 checkpoint 的 child 数。不过，它足以说明实验必须包含低复用场景。[DSec §4.4](https://arxiv.org/html/2609.22978v1#S4.SS4)

DSec 还讨论了 pmem 地址范围的 `struct page` 成本。当前第 08 轮缓存文档恰好记录了 4 GiB DAX window 约需 64 MiB／guest 的固定元数据。这意味着判断共享盈亏时，要把随地址窗口增长的元数据与实际驻留的共享文件页分别计量。[DSec §5.2](https://arxiv.org/html/2609.22978v1#S5.SS2)、[本地第 08 轮缓存说明](../../incremental-dax/docs/ARCHITECTURE.md)

根据上述文献与当前实现，我建议把可争取的贡献集中在四个可验证命题。以下是本报告的研究建议，不是已证明的新颖性结论：

1. **持续产生的文件历史可以低成本进入跨 VM 物理共享。** 证明 upper 原文件封层、来源身份继承及增量索引避免了重新打包／复制；在深历史和大量稀疏修改下仍保持可控成本。
2. **共享不依赖 fork 时文件已在 guest 内存快照中。** 对比未在父进程热集中的文件，以及被回收后各 child 再读的文件；测量新增私有文件缓存是否再次随实例数增加。
3. **运行中保留 POSIX 可见状态并完成安全交接。** 核对 read/write/mmap、fd/VMA、unlink-open、truncate、并发写回、freeze 和恢复；通过故障测试保证旧层不可再写、新视图不会错绑。这部分不能由“磁盘块已共享”替代。
4. **在固定物理内存预算下提升有效 rollout 产出。** 同时报告额外 checkpoint 开销、私有写入成本、共享页驻留成本、控制器索引和 guest 固定元数据，最终测可承载环境数及 batch/训练关键路径。

下面六组实验最能补足论证，建议先做前三组。

| 实验问题 | 控制与对照 | 核心观测 |
| --- | --- | --- |
| 新历史是否比 base-only DAX 多共享？ | AgentENV/block、同配置 base-DAX、incremental DAX；相同分叉与工具轨迹 | 按 base/history/private 分类的唯一物理页、增量 PSS、checkpoint 成本 |
| 能否承接真实中间恢复？ | 优先 SPROUT 式逐 turn 文件系统 checkpoint，其次 TVCache prefix fork；保留无中途 fork 的 GRPO 对照 | fork/restore 完成时间、首次工具完成时间、后缀 first-touch、并发 child 与 snapshot lifetime |
| 何时共享不划算？ | fanout 1/2/4/8/16；低重叠、写密集、父热／父冷、自然内存压力 | 绝对节省字节、GiB·s、refault、p95/p99、固定元数据；寻找 break-even |
| 历史和 epoch 变长后是否退化？ | checkpoint 深度、唯一修改页数、同文件并发写、mmap 工作集、分支回收交叉扫描 | 索引与回执增长、锁等待、私有页预算、冻结暂停、GC、mmap 不可回收页 |
| 预热是否在正确位置花预算？ | payload-prefix 预热、无预热、REAP/FaaSnap 式访问工作集预热 | 总准备字节、浪费预热、首触等待、后台 CPU；明确 guest-cold/host-cold/remote-cold |
| 是否提高真实训练效率？ | 固定模型、采样量、policy 版本策略与 CPU/内存预算；paired replay 后再 online | rollout/s、完整 batch 时间、GPU 等待、最终 reward；控制算法与调度变化 |

不要将总 RSS 相加当作共享后的物理内存；PSS 应覆盖相关进程，并与独立 backing 驻留计量协调，避免重复加同一页。文件内容节省和整机节省分别报告。对照也应保留合法的 snapshot-memory CoW、回收和预取能力，避免只打败一个没有缓存优化的弱 baseline。

建议的阅读顺序是：先读 TClone §4.3、DADI §6 和 CPC 全文，确定机制边界；随后读 SPROUT §3.3 与 TVCache Appendix E，确定可执行 workload 合约；最后结合 Satori、VenusRL、DSec、SnapShare 建立完整的共享与内存预算模型。实现层的深挖再按 NOVA-Fortis、REAP/FaaSnap、Medes 的顺序推进。

每周检索的可复制 prompt 保存在 [weekly-literature-task-prompt.txt](weekly-literature-task-prompt.txt)。其中包含足够的项目背景，不依赖访问本机目录。ChatGPT 官方文档说明网页版任务不能直接操作本地文件夹，并建议先在普通聊天中试跑，再安排重复执行；可在支持该功能的界面核对已保存的时间与下一次运行。[ChatGPT Scheduled tasks](https://learn.chatgpt.com/docs/automations)
