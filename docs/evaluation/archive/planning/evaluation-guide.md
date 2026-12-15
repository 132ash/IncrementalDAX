# 早期论文评测方案（设计存档）

最新的[四组消融实验](../../../../evaluation/ablation/README.md)已于 2026-12-15 完成。每次四路回放前均验收宿主镜像驻留 0 B，见[72 次实测与局限](../../results/FAIR-RESULTS.md)。

本篇保留选型和实验设计讨论。原计划包含未实施的任务、基线及消融，编号、同栈要求和缓存操作只适用于当时的方案。2026-12-14 按[统一步骤](../../../../evaluation/README.md)运行三个任务和三种策略，保留自然宿主缓存，使用两个系统各自的 guest 和 I/O 配置。该批测量和局限见[自然缓存历史报告](../2026-12-14/RESULTS.md)。

## 1. 对标顶会论文的实验组织借鉴

在设计评估框架前，先明确从四篇参考论文中分别吸收哪些结构与方法论精髓：

| 参考论文 | 会议与领域 | 核心评估组织亮点 | 对 IncrementalDAX Evaluation 的具体借鉴 |
| :--- | :--- | :--- | :--- |
| **RASK** | **FAST '26**<br/>云块存储索引 | ① **4 个真实大厂生产 Trace** 驱动 Macrobenchmarks；<br/>② 覆盖 **10 个正交 SOTA Baseline**；<br/>③ 清晰拆分为 *Macrobenchmarks → Component Microbenchmarks → Sensitivity Analysis → System Integration (RocksDB)*；<br/>④ 对内部阈值（split/merge threshold）与负载特征（读写比、连续性、偏斜度）做完整敏感性扫描。 | 采用 **Macro → Rollout & Density → Multi-Gen → Microbenchmark & Ablation → Sensitivity** 的五层递进结构；对 IDAX 关键阈值（`short_read_threshold`、`min_liveness`、`max_sources`、`prefault_budget`）补充系统参数敏感性曲线；区分独立原型（`idaxfs`）与生产沙箱集成（`IDAX_sandbox`）。 |
| **AgileLog** | **SOSP '26**<br/>UIUC DASSL<br/>Agent 共享日志 | ① 围绕清晰 **Evaluation Questions** 展开；<br/>② 独立评估 **原语代价（Fork Latency / Metadata）**、**嵌套分叉扩展性**、**性能与逻辑隔离（Performance Isolation，含异常/重负载分支对兄弟尾延迟的影响）**；<br/>③ 选用 **3 类异构真实 Agent 应用**，强调生产关键路径 $p_{99}$ 不退化。 | 在原有功能写隔离之上，新增 **兄弟并发性能隔离评估**（重 I/O 或密集覆写分支是否拉高正常兄弟沙箱的 $p_{99}$ 工具延迟）；按“原语延迟/元数据 → 并发与深度扩展 → 端到端多应用”组织叙事。 |
| **TVCache** | **ICML / Systems**<br/>RL Agent 状态缓存 | ① **跨领域多类型 Agent Workload**（Terminal-Bench、SQL 数据库、多模态视频分析），而非单一代码仓库；<br/>② 明确区分 **同步快照（关键路径）vs 异步派生（后台）**；<br/>③ 强调 **Tool Call Graph (TCG)** 动态最长前缀命中、端到端 Rollout 延迟与 **RL 策略正确性零退化**。 | 扩充 Workload 至 Terminal-Bench / EnvBench / RepoLaunch / SWE-bench 四大来源；将 TVCache Rollout 从静态遍历升级为**动态到达 + TCG 前缀命中 + 缓存淘汰**的真实在线模拟；量化工具执行与快照阻塞对整体 Rollout 吞吐的影响。 |
| **DeltaBox** *(仅参考实验方法，不作为 Baseline)* | **Systems '26**<br/>Agent 毫秒级 C/R | ① **离线确定性轨迹回放**（无在线 LLM API 噪声，精确复现内存、写放大与扩展性）；<br/>② **状态管理开销占比拆解**（Checkpoint/Rollback 占整条轨迹时间比例）；<br/>③ 评估 **深度树搜索 / MCTS** 与 **固定资源预算下的探索吞吐提升**。 | 借鉴其**无在线 API 确定性回放**、**状态管理开销拆解**与**MCTS/Beam Search 深度树搜索**设置；新增“固定单机内存预算下 OOM-free 并发度与探索吞吐提升”实验。**（严禁将 DeltaBox 列为性能对比 Baseline，详见 §2.3。）** |

---

## 2. Baseline 选型体系（外部正交系统 + 参照锚点 + 自身消融清晰分层）

顶级存储与系统会议审稿最看重三件事：**① 避免只和单一系统变体或自身消融对比（必须纳入独立外部强相关系统）**；**② 覆盖所有合理的替代路线（封堵审稿人“为什么不用 X？”的反问）**；**③ 严守隔离边界公平性（跨安全模型只作参照锚点，不做同级混比）**。

### 2.1 一等系统级主对比 Baseline（4 条正交强隔离 MicroVM 路线）

所有主对比系统均运行在**硬件虚拟化 MicroVM 强隔离边界**下（同栈对比统一使用 Linux `6.19.9` 内核与 `O_DIRECT` + durable `FLUSH` 语义；跨 VMM 外部系统明确注明 VMM 差异并保持相同工作负载与宿主锁频条件）：

| 编号 | Baseline 名称 | 实现方式与配置 | 代表的技术路线 | 在论文中的核心定位（回答哪个审稿拷问） | 纳入范围 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| **B1** | **Vanilla Firecracker Snapshot**<br/>*(E2B-style 通用基线)* | 原生 Firecracker + `ext4` (`cp --reflink=auto`) + 原生文件快照/恢复（`MAP_PRIVATE`） | 工业界最普遍的商用微虚机 Agent 沙箱栈（如 E2B 模式） | **业界基础锚点**：展示通用微虚机在多代分叉、RAM/磁盘快照膨胀与文件缓存重复上的真实起点，避免审稿人低估问题规模。 | **主矩阵必测**（Exp-1a + 饱和密度） |
| **B2** | **AgentENV (OverlayBD)**<br/>*(主同栈强基线 + 省内存变体)* | 拆为三个生产配置：<br/>• **B2a (`OBD-Preserve`)**：原版 AgentENV + OverlayBD (`O_DIRECT`, durable `FLUSH`)，保留页缓存；<br/>• **B2b (`OBD-Reclaim`)**：开启 `drop_caches` 或 AgentENV 原生 **DAMON + Balloon** 空闲页回收；<br/>• **B2c (`OBD+KSM`)**：宿主机开启 Linux **KSM**（默认 / 激进扫描 `pages_to_scan=2000, sleep_millisecs=10`）。 | 生产级块设备 CoW + 增量 RAM 快照，以及牺牲缓存（DAMON）或事后扫描（KSM）的省内存路线 | **同栈主对照与官方卖点直面**：<br/>• 对 B2a：证明块 CoW + RAM CoW 仍有 56%–73% 文件缓存冗余；<br/>• 对 B2b：量化 DAMON/清缓存引发的冷读延迟雪崩与主缺页暴涨；<br/>• 对 B2c：实测 KSM 收敛滞后与宿主机 `ksmd` CPU 税，凸显 IDAX 构造即共享优势。 | **全量必测**（所有 Macro / Rollout / Scaling） |
| **B3** | **`VirtioFS-DAX + OverlayFS`**<br/>*(外部社区/Kata 标准路线)* | QEMU 8.2.2（复用 `idaxfs/` 平台）+ Rust `virtiofsd` + DAX 窗口 + 宿主机 `OverlayFS` / `reflink` 分层 | Linux 内核社区与 **Kata Containers** 跨 VM 共享宿主机页缓存的官方标准路线 | **直面存储/FS 审稿人必问**：“为什么不用标准 `virtiofs-dax` 配合宿主机 OverlayFS 分层？”——实测暴露 FUSE 万级小文件 RPC 风暴、OverlayFS 大文件整文件 copy-up、以及活 VM 快照/分叉连续性受限。 | **核心必测**（主矩阵 + 小文件/大文件微基准） |
| **B4** | **`TrEnv-X`**<br/>*(历史动机实验，外部检出)* | [`TRENVX_ROOT`](../../../../moti/experiments/environment.md)（Cloud Hypervisor + `virtio-pmem` FS-DAX + `mm-template`） | SOSP '24 扩展版，学术界最具代表性的 MicroVM 静态 DAX 共享方案 | **外部 SOTA 横向对照**：在 Cold GRPO 上验证 IDAX 达到不输 TrEnv-X 的静态共享效率；在 Setup-Prefix / 增量任务上实测 TrEnv-X 运行期新写入不共享或离线 `tar+mkfs` 耗时 ~3 s 且丢失进程态的硬伤。 | **核心必测**（静态 vs 运行期增量对照专节） |

> **可选加分外部基线**：若工程人力充裕，可在静态/启动对比中增补 **`Nydus + EROFS (+ virtio-pmem)`** 作为云原生只读镜像层去重代表。

### 2.2 跨隔离边界参照锚点（Reference Anchors，不作同级胜负比较）

借鉴 **DeltaBox** 与 **TimeTravelContainer (TTC)** 的高明评测方式，以下两类不同隔离边界的系统仅作为**图中虚线锚点或单小节参照**，明确标明安全模型差异：

| 编号 | 参照系统 | 隔离边界 | 在论文中的战略定位 |
| :---: | :--- | :--- | :--- |
| **R1** | **`Docker / containerd + OverlayFS`** | 共享宿主机内核（弱隔离） | **共享内存理论下界锚点（Ideal Sharing Lower Bound）**：在内存与密度图中以虚线标出，直观证明原版 MicroVM 为强隔离付出了 2×–3× 内存税，而 IDAX 在保持 100% 硬件隔离下将内存拉近至容器水平！ |
| **R2** | **`gVisor (runsc)`** *(可选，2–3 个 I/O/构建任务)* | 用户态内核拦截（回应 TTC 路线） | **回击用户态内核共享方案**：在 `reshard-c4-data`、`log4j2`、`prettier` 上实测 gVisor 的系统调用拦截开销（工具执行慢 2×–5×+），反衬 IDAX 在原生 Linux 6.19 内核中工具 CPU 基本持平（−0.6%～+1.5%）。 |

### 2.3 自身机制消融对照组（移出外部 Baseline，统一归入 §E.4 Ablations）

原方案中的以下 3 个同栈变体实质上是 IDAX 的内部开关消融，**不再混称系统级 Baseline**，统一用于 §E.4 精确量化每项核心机制的净贡献：
- **`A1 Static-DAX`**（同栈 IDAX 关闭增量封层，等价“理想化同栈 TrEnv-X”，隔离 VMM 差异精准测算增量封层净收益）；
- **`A2 RAM-CoW-Only`**（同栈 IDAX 关闭 `handoff` 与显式 `zeroed` RAM 导出，直接回答“为什么不能把文件缓存留在父 RAM 快照里靠 CoW 共享”）；
- **`A3 Full-Suffix Compaction`**（同栈 IDAX 设 `IDAX_COMPACT_SELECTIVE=off`，精准量化传统全后缀合并撕裂老/新兄弟热页共享与 1,427× 写放大的代价）。

### 2.4 明确声明：为什么**不将 DeltaBox 作为主性能 Baseline**？
论文的 Evaluation 与 Related Work 中需清晰界定边界，**不将 DeltaBox 纳入性能对比 Baseline**，原因有三点：
1. **隔离信任边界与核心问题正交**：DeltaBox（DeltaState / DeltaFS / DeltaCR）聚焦单 VM/容器内的毫秒级回滚延迟（~2–14 ms，依赖 OverlayFS 层切换与进程级 CRIU/fork），并不解决多个强隔离并发 MicroVM 之间宿主机物理文件缓存 $N$ 倍重复与增量 RAM 快照剥离的问题；
2. **正确定位**：在 *Related Work* 中正面对比 DeltaBox 与 TimeTravelContainer，在 *Evaluation Methodology* 中吸收 DeltaBox 的离线确定性回放、状态开销占比拆解与 MCTS 树搜索评估范式。

---

## 3. 更完善的 Workload 选型体系

当前仅有的 3 个 SWE 代码修复任务（Xarray / Sphinx / Prettier）存在**生态单一**与**运行期增量写热集过小**两大短板。基于 [`docs/evaluation/archive/planning/candidates.md`](candidates.md) 中已调研的 18 个真实 Agent 任务，我们按**四个正交维度**构建新的分层 Workload 体系：

1. **领域与语言生态多样性**：覆盖 Python（科学计算/ML/文本）、JS/TS（Node.js）、Java（JVM/Maven）、C/C++（CMake/Cython）、Vim/Shell；
2. **静态基础热集 vs 运行期增量热集（核心选型轴！）**：
   - **静态主导型**：基础镜像已有大型代码库与依赖（验证基础层跨 VM 共享 + 页级修改隔离）；
   - **运行期增量主导型**：运行期下载数据集/模型权重、安装 JDK/依赖或编译产物后再分叉（**核心杀手锏场景：彻底拉开 IDAX 增量封层与 B4 Static-DAX 的差距！**）；
3. **文件访问模式画像**：大单文件扫描与局部修改、近万个小文件目录遍历与重分片、`mmap` 大模型权重与动态库、高频覆写编译中间产物；
4. **实验可控性与离线确定性**：支持网络依赖预缓存/本地镜像固化、固定随机数与 git commit、稳定退出码与客观验证器（测试数/哈希/模型精度）。

### 3.1 Tier 1：核心主矩阵真实任务（推荐 8 项，4 大类 × 2 代表）

| 类别 | # | 任务 ID（对应 [`workload.md`](candidates.md)） | 来源 / 语言 | 工作负载核心画像 | 运行期增量共享特征 | 核心验证价值（精准打击哪个 Baseline） |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **A. 软件工程代码修复**<br/>*(Read-Heavy Base + Mixed Edit)* | 1 | **`pydata__xarray-6992`** *(已集成)* | SWE-bench<br/>Python / pytest | 大型科学计算依赖树（NumPy/Pandas），最大基础文件缓存 | 低–中（补丁 + `__pycache__`） | 保留历史连续性；大 Python 工作集下的基础共享与多分支验证（打 **B1/B2/B3/B5**） |
| | 2 | **`prettier__prettier-6604`** *(已集成)* | SWE-PolyBench<br/>JS / TS / Node | 海量 `node_modules` 散碎小文件 + 高 V8 匿名堆；分支共享 inspect 段 | 低–中（补丁 + Jest 缓存） | 检验密集小文件 + 高匿名堆占比下的稳健性与 TVCache 前缀复用（打 **B1/B3**） |
| **B. 大规模文件与数据处理**<br/>*(Data-Intensive / I/O Heavy)* | 3 | **`large-scale-text-editing`** *(调研 P0)* | Terminal-Bench 2.1<br/>Vim / Ex / Shell | **100 万行 CSV 大单文件**扫描、宏编辑、修改与比对；无重依赖噪音 | **中–高**（中间处理副本与分步编辑产物） | 纯净放大**大文件页缓存共享**与**4 KiB 页级写时私有化**（直接击穿 OverlayFS 整文件 copy-up 痛点，打 **B1/B2/B3**） |
| | 4 | **`reshard-c4-data`** *(调研 优先级 1)* | Terminal-Bench 2.1<br/>Python / Shell | **9,898 文件 / ~780 MiB** 输入目录遍历、重分片写入与全量哈希校验（36 步） | **高**（重分片中间目录可作为下游校验/恢复分支共享输入） | 高压考验**海量文件目录遍历 + 短期 `read` 窗口 + 多分支共同大输入与私有输出分离**（打 **B1/B2/B4**） |
| **C. 运行期环境搭建与编译**<br/>*(Runtime Incremental Env & Build)* | 5 | **`apache__logging-log4j2`** *(调研 优先级 2)* | EnvBench (JVM)<br/>Java 17 / Maven | 运行期安装 **Java 17 JDK** + 拉取 Maven JAR 依赖缓存 + `mvn compile` | **极高**（运行期新写入数百 MiB JDK 与 `.m2` 依赖后分叉不同修复/测试分支） | **增量封层王牌场景 #1**：JDK 与 JAR 均在运行期落盘，**B4 Static-DAX 对其共享率为 0%**，而 IDAX 在 Checkpoint 后实现 100% 跨子分支共享！ |
| | 6 | **`mozilla__pdf.js-20957`** *(调研 优先级 4)*<br/>*(或 `build-cython-ext`)* | RepoLaunch<br/>Node.js / Gulp *(或 Cython/C)* | 运行期执行 `npm ci` 安装依赖树 + 转译构建 + 1,127 specs CLI 测试 | **极高**（运行期生成大量 `node_modules` 与构建产物后分叉多路测试/修复） | 检验高密度小文件新写层的**批量交接（`handoff_batch`）+ 增量共享**，对比 **B1 / B4 Static-DAX** |
| **D. ML 训练与推理服务**<br/>*(AI/ML Artifact & `mmap` Weights)* | 7 | **`hf-model-inference`** *(调研 优先级 3)* | Terminal-Bench 2.1<br/>Python / PyTorch / Flask | 运行期下载 **~255 MiB `model.safetensors`** + CPU PyTorch 库 + 后台 Flask 服务 | **极高**（运行期写入大模型权重，随后通过 **`mmap`** 被多分支/多并发服务加载） | **增量封层王牌场景 #2**：同时击中 **运行期新增大文件 + `mmap` 权重共享（1 GiB 紧凑窗口）+ 后台常驻服务进程态连续性**（全面碾压 **B4 Static-DAX** 与无法保进程态的离线打包方案！） |
| | 8 | **`train-fasttext`** *(调研 Issue #281)* | Terminal-Bench 2.1<br/>Python / FastText | Yelp Parquet 大数据集读取 + 文本预处理 + 模型训练（实测 Guest Cached **598.9 MiB**） | **高**（数据清洗/预处理完成后 Checkpoint，分叉多组超参/训练策略探索） | **最高文件缓存工作集**代表，验证重度数据读取 + 预处理增量层共享 + 模型输出私有写入（打 **B1/B2/B3/B4**） |

> **注**：已集成的 **`sphinx-doc__sphinx-7590`** 保留在套件中作为第 9 项兼容回归基线（可与 `xarray`、`prettier` 共同保持与历史 `idaxfs` / `moti` 数据的完整对齐；若主表需控制 8 项，可将 `sphinx` 归入附录或三仓库历史对照子节）。

### 3.2 Tier 2：专项扩展与极端压力任务（推荐 3 项，按需选测）

| 任务 ID | 对应调研 | 专项评估用途 |
| :--- | :--- | :--- |
| **`caffe-cifar-10`** | T1 优先（~500 回合，C++ 编译 + 500 iter 训练） | **真实任务多代演化与 Compaction 宏基准**：天然包含“源码解压 → 编译产生大量中间 `.o` → 训练读写数据与模型 checkpoint 覆写”多阶段，取代纯人工合成脚本验证 10+ 代活链演进与 Selective Compaction！ |
| **`duckdb__duckdb-23413`** | 调研 优先级 5（C++/CMake 2 路编译 + 4,519 测试） | **重型原生 C++ 工具链与高写放大压力测试**：大量头文件/编译器只读共享 + 巨量 `.o` 私有写入，检验写隔离下高 I/O 负载的性能边界与磁盘空间收敛。 |
| **`count-dataset-tokens`** | Issue #281（实测 380.8 MiB，运行期下载数据集与 Qwen Tokenizer） | **静态镜像 vs 运行期新增数据纯净对比实验**：初始镜像极精简、全部数据在运行期落盘，与 `train-fasttext`（镜像预置数据）成对对照，直观呈现“静态 DAX vs 增量 DAX”的机制分界。 |

### 3.3 Tier 3：机制与隔离合成微基准（参考 RASK & AgileLog，6 项）

保留并扩展现有 K1–K3 与 `handoff_workloads.py`：
- **M1（页级写隔离 vs Copy-up）**：在 `100 MiB` 共享只读文件上修改 `4 KiB / 64 KiB / 1 MiB`，量化 IDAX 页级写时私有化延迟与剩余共享率（对比 OverlayFS 整文件 copy-up 行为）；
- **M2（活跃游标交接扩展性，原 K1）**：固定 `100` 活跃新写文件，扫描历史只读文件数 `1k / 10k / 50k / 100k`，验证交接耗时与历史文件总数无关（$O(\text{active})$ 而非 $O(\text{total})$）；
- **M3（双窗口元数据与读写比例，原 K2 扩展）**：扫描小文件数量、文件尺寸（`4 KiB`–`16 MiB`）与 `read()` vs `mmap()` 比例，量化短期 `read` 窗口与 1 GiB 紧凑 `mmap` 窗口的收益与 CPU 代价；
- **M4（长链多代覆写与小残余钉死，原 F2/F3/F4/K3）**：12–300 代连续覆写 + `16 KiB` 残余，对比 `GC-off`、`GC-only`、`Full-Suffix`、`Selective Compact`；
- **M5（参数敏感性扫描，参考 RASK）**：逐一扫描核心阈值（见 §5.5）；
- **M6（多分支性能隔离，参考 AgileLog）**：4–8 并发同源子沙箱中，1 个“噪点/异常兄弟（Noisy Sibling）”执行高强度随机写/编译/大文件覆写，测量其余正常兄弟沙箱的工具调用中位数与 $p_{99}$ 延迟变化。

### 3.4 新 Workload 接入与预 Profiling 门禁（必须先过审再跑正式矩阵）

每从 [`workload.md`](candidates.md) 接入一个新任务，必须先通过以下 5 步门禁检查：
1. **离线固化（Offline Pinning）**：所有运行期下载（HuggingFace 模型、Maven JAR、npm 包、C4/Yelp/OpenThoughts 数据集）必须镜像至本地内网服务/本地 HTTP/Registry 缓存并校验 SHA256，严禁实验阶段访问公网导致网络抖动或版本漂移；
2. **单机预 Profiling（不可轻信 `Guest Cached`）**：先在单沙箱实测① 镜像体积、② 实际触碰的文件数与热工作集大小（Host PFN）、③ 运行期新写入且在后续步骤被重读的字节占比（增量共享潜力）、④ 匿名堆占比与后台守护进程；
3. **确定性轨迹冻结与自然切点标定**：将成功/探索轨迹冻结为标准 `rollouts.json` + `segments/*/actions.tsv`，剔除硬编码 IP/PID 依赖；同时记录每步原始 LLM 推理间隔（用于 Think-Time 分布）；
4. **验证器对齐**：确认退出码向量、最终产物（补丁/输出文件哈希/模型文件/测试通过数）在所有 Baseline 上可逐字节或按确定性断言核验；
5. **诚实剔除标准**：若某任务预 Profiling 发现单次总文件工作集 `< 30 MiB` 或运行期非确定性无法收敛，则明确归档原因而不强塞进主矩阵。

---

## 4. 完整且真实的 Rollout 方式设计

强化学习（RL）后训练与测试时扩展（Test-Time Scaling）中的沙箱调度远不止“固定两切点分 3 子”。为了确保评估的**完整性（覆盖主流范式）**与**真实性（还原生产系统动态特征）**，设计 **5 种递进的真实 Rollout 模式**。

```mermaid
flowchart TB
  subgraph M1["Mode 1: Flat Parallel (GRPO / BoN)"]
    R0["Base / Setup Ckpt"] --> G1["Rollout 1"]
    R0 --> G2["Rollout 2"]
    R0 --> GN["... Rollout G (G=4..32)"]
  end

  subgraph M2["Mode 2: Adaptive Branching (BPO / Tree-GRPO)"]
    B0["Backbone"] -->|"高熵切点 t1"| B1["Branch 1..K"]
    B0 -->|"高熵切点 t2"| B2["Branch 1..K"]
    B1 -->|"二级分叉 t3"| B1a["Sub-Branch"]
  end

  subgraph M3["Mode 3: Online Prefix Cache (TVCache TCG)"]
    T0["Async Trajectory Stream"] --> TCG["Dynamic TCG<br/>LPM Hit / Miss + LRU Evict"]
    TCG -->|"Sync Snap + Async Fork"| T1["Active Sandboxes"]
  end

  subgraph M4["Mode 4: Deep Tree Search (MCTS / Beam)"]
    D0["Gen 0"] --> D1["Gen 1 (Expand B)"]
    D1 -->|"Prune Low-Score"| D2["Gen 2..12 (Keep Top-B)"]
    D2 -->|"Backtrack"| D3["Re-Expand Ancestor"]
  end

  subgraph M5["Mode 5: Multi-Task Staggered Cluster"]
    Q["Task A + B + C Mixed Arrivals<br/>+ Realistic LLM Think-Time (2-15s)"] --> Pool["Fixed Memory Cap Host<br/>(Saturation Density & Throughput)"]
  end
```

### Mode 1：扁平并发 Rollout — GRPO / Best-of-N（两类真实形态）
标准 On-Policy RL（如 DeepSeek-R1、verl、OpenRLHF）和 Test-Time Best-of-N 的最基础形态，需拆分为两个真实子模式：
- **Mode 1a：Cold-Start GRPO（基础镜像直接并行）**
  - *行为*：$G \in \{4, 8, 16\}$ 个沙箱同时从同一基础镜像冷启动，各自独立完整执行轨迹（0 次运行期 checkpoint）。
  - *真实性意义*：检验基础代码库、编译器与语言运行时在海量独立沙箱间的跨 VM 共享与冷启动延迟；代表无需预置环境安装的标准 SWE-bench GRPO。
- **Mode 1b：Setup-Prefix GRPO / Warm-Env Best-of-N（先搭建环境后并行扇出）**
  - *行为*：先启动 1 个沙箱完成环境初始化/依赖安装/数据下载/构建（如 `log4j2` 装完 JDK、`hf-model-inference` 下完权重、`pdf.js` 跑完 `npm ci`、`train-fasttext` 完成数据清洗），执行 **1 次 Checkpoint 封层**，随后并行 fork 出 $G \in \{4, 8, 16\}$ 个子沙箱执行独立探索与测试。
  - *真实性意义*：**生产级 RL 训练与评测极其常见**（避免 $G$ 个沙箱重复下载/安装环境浪费数分钟），且直接构成 **IDAX（增量封层共享新装环境）vs B4 Static-DAX（新装环境完全不共享）** 的最公平主战场！

### Mode 2：高不确定性自适应分支 — BPO / Tree-GRPO（非对称多级分叉）
- *真实来源*：Branching Policy Optimization (BPO) 与 Tree-GRPO（沿主干在策略高熵/不确定步骤处保存快照并分叉 $K$ 个兄弟以降低优势估计方差）。
- *对现有实现的真实性升级*：
  1. **真实语义切点**：切点不再是机械的“第 2 段 / 第 4 段”，而是锚定真实轨迹中的**关键决策/不确定事件**（例如：① 复现 bug 后形成多种修复思路；② 初次编译/测试报错后分支排查；③ 数据清洗后尝试不同建模/压缩算法）；
  2. **非对称多级树（Depth 2–4, Fan-out $K=2..4$）**：支持从子分支进一步二级分叉（如 $1 \rightarrow 3 \rightarrow 2 \times 2$），并模拟真实**兄弟异步完成与提前回收**（快的分支跑完即销毁，慢的长尾分支继续运行，避免人为把所有已结束叶节点强行保活到最后造成失真峰值）。

### Mode 3：在线有状态前缀树缓存 — Online TVCache（动态 TCG + 异步派生 + 缓存淘汰）
- *真实来源*：TVCache（为多轮 RL post-training 维护动态 Tool Call Graph，使用最长前缀匹配 LPM 复用已有工具输出与最近快照）。
- *对现有实现的真实性升级*（彻底告别静态串行遍历）：
  1. **真实多轨迹异步流**：基于同一任务的 8–16 条真实采样轨迹（或带真实前缀重合的多温度/多轮轨迹集合），按泊松或错峰时间间隔到达 TCG 调度器；
  2. **同步快照 + 后台异步 Fork**：严格还原 TVCache 机制——命中前缀时零沙箱执行直接返回缓存输出；未命中时从最近公共祖先快照恢复，在昂贵工具边界执行同步 checkpoint，后台异步派生新槽位；
  3. **有界快照缓存与 LRU/收益驱逐**：给 TCG 快照池设定真实容量上限（如最多保留 $M$ 个中间快照），当新分支不断涌入时触发旧快照淘汰——**真实地在线激发 IDAX 的 `NativeBlockGC` 与 Selective Compaction**，检验缓存命中加速与内存受控的协同效果。

### Mode 4：深度迭代树搜索与回溯 — MCTS / Beam Search（多代长链 + 剪枝 + 回溯）
- *真实来源*：SWE-Search、AlphaCode/Test-Time Search 及 DeltaBox 关注的多步 MCTS / Beam Search。
- *真实工作流*：在真实任务（如多轮代码调试、参数搜索、`caffe-cifar-10` 迭代训练、或 10+ 步终端任务）上执行 **深度 $D = 6..12$ 代、Beam Width $B = 2..4$** 的树搜索：
  - 每一代从当前 Top-$B$ 节点各扩展 $K=2$ 个子节点（执行真实工具动作 + 验证打分）；
  - **剪枝回收（Prune）**：销毁低分分支，保留高分节点并封层进入下一代；
  - **回溯扩展（Backtrack）**：模拟 MCTS UCB 机制，偶发回溯至 2–3 代前的较优祖先节点重新分叉（**天然制造“老兄弟与新分支长期共存”的真实场景**！）。
- *核心评估价值*：这是**真实任务级别**检验多代增量封层、老/新兄弟热页共存共享（打 **B6 Full-Suffix Compaction**）以及长链空间收敛的最佳载体。

### Mode 5：多任务混部与真实 Think-Time 集群模拟（Cluster-Realistic Staggered Serving）
- *为什么必须有 Mode 5？*
  现有实验全是“单任务 + 零 Think Time 背靠背狂跑命令”，与真实 RL 训练/服务集群存在三大偏差：
  1. **Think Time 决定真实内存时间积分与并发度**：真实 Agent 每执行 1 次 bash/工具调用后，都要将 stdout 回传给 LLM 等待 **2–15 秒**生成下一条指令。在这段空闲窗口里，沙箱虽然不占 CPU，却**必须驻留在物理内存中**（这正是单机 CPU 未满但内存先 OOM 的根本原因！）；
  2. **公平评测 KSM 与 DAMON**：零 Think Time 下沙箱几秒就销毁，KSM 根本没机会扫描、DAMON 也没机会识别冷页，审稿人会质疑“你故意让 KSM/DAMON 没时间工作”。注入真实 Think Time 后再测 **B2 (DAMON)** 与 **B3 (KSM)**，既极其公平，又能真实暴露 DAMON 驱逐热页后下一轮唤醒的冷读惩罚以及 KSM 扫描的持续 CPU 代价；
  3. **真实多任务混部（Multi-Tenant Heterogeneity）**：单机同时混跑 3–4 个不同任务（如 `xarray` + `hf-model-inference` + `reshard-c4-data` + `log4j2`）的 Rollout Group，检验共享层在混合租户下的真实内存节省与整体单机吞吐（**trajectories/hour**）。
- *Think-Time 注入协议*：从原始真实轨迹每步记录的 `output_tokens` 出发，结合主流开源推理引擎（如 vLLM 运行 Qwen / DeepSeek-R1）的实测延迟分布 $t_{\text{think}} = t_{\text{TTFT}} + t_{\text{TPOT}} \cdot N_{\text{out}}$，在宿主侧以固定随机种子注入确定性等待，**不消耗任何真实 LLM API 费用、保持 100% 可复现**。

### 4.6 缺失专有云厂商 Trace 时的“四层真实性保障方案”

相比 RASK (FAST '26) 拥有大厂生产云块存储 Trace，AI Agent 沙箱目前尚无统一的云端集群公开请求 Trace。为彻底打消审稿人对真实性的顾虑，实验严格执行四层真实性约束（初版任务整合计划见 Git `e3e75654`）：
1. **单任务与多分支轨迹 100% 采自公开多轨迹库（绝不编造分支树）**：所有 SWE-bench / Terminal-Bench 2.1 / EnvBench / RepoLaunch 任务的分支树与公共前缀，均由同一 `task_id` 下多个真实公开 LLM trial（如 `SWE-Gym/OpenHands-Sampled-Trajectories`、`SWE-bench/SWE-smith-trajectories`、`Lottolabs/terminal-bench-2.1-qwen3.8-27b-traces`、`TberiusJunyao/T1-Terminal-Bench-2.1-Trajectories`、`openguardrails/terminal-bench-2.1-deepseek-v4-flash-trajectories`、`JetBrains-Research/EnvBench-trajectories`）自动计算真实最长公共前缀树（LPM Trie）构建；所有轨迹均记录完整 `provenance.json`，严禁脚本合成或人工伪造假分支；
2. **集群混部到达借用权威公开生产 Trace**：Mode 5 多任务混部到达时间戳直接复用 **Azure Functions Trace** 或 **BurstGPT / Mooncake 公开 LLM Serving 到达 Trace**（按单机并发预算同比缩放），自然呈现突发波峰（burstiness）与重尾到达间隔；
3. **关键环境因子敏感性扫描**：对集群级不确定参数做全区间扫描——Think-Time（`0 s / 3–5 s / 10–20 s`）、静态与增量任务混部比例（`100:0 → 50:50 → 0:100`）、并发扇出度与树深（$N \in \{1..32\}, D \in \{1..12\}$），证明收益在宽广参数空间内稳健成立；
4. **真连 LLM 小规模在线核验（Live-LLM Sanity Check）**：主矩阵保持离线确定性回放保公平，在 §E.5 末尾补充 1–2 个任务真实接入 DeepSeek / 本地 vLLM 跑 1 组 8 并发实时 GRPO/MCTS，验证离线回放与真实在线运行的内存与快照占比高度吻合。

---

## 5. 顶会论文级 Evaluation 完整组织蓝图（§E.0 – §E.5，已合并原 E.1 & E.2）

对照 **RASK (FAST '26)** 与 **AgileLog (SOSP '26)** 的论文结构，将原 E.1（跨领域宏基准）与原 E.2（Rollout 策略对比）合并为一个结构更紧凑、无重复测量的宏基准大节，最终形成 **1 节实验设置 + 5 个核心评估小节（对应 EQ1–EQ5）**：

### §E.0 实验环境、公平性协议与统计口径
- **硬件与平台建议（强烈建议升级）**：
  - **主实验尽量迁移至物理机（Bare-Metal Host，双路 Xeon + 256/512 GiB RAM，锁频 + 关 KSM 默认）或大容量专用宿主**，彻底消除当前 24 GiB L1 嵌套 KVM 导致的“无法做高并发饱和密度压测”与“嵌套 EPT 额外开销”两大质疑；
  - 若受权限限制仍使用 L1 KVM，至少为饱和密度实验分配独立大容量内存（如 64–128 GiB）或使用标准 cgroup v2 内存硬上限（`memory.max`）构造可控内存墙，并在文中诚实说明嵌套虚拟化环境及校准误差。
- **对称公平性铁律**：继承 [同栈历史实验](../../../design/06-evaluation-methodology.md) 的全部门禁（同内核 `6.19.9`、同 `O_DIRECT` + `FLUSH`、轮前清宿主页缓存、严格反序交替执行、零残留核验）。
- **统计严谨性升级**：
  - 所有主矩阵与扩展性实验由当前的 2 轮提升至 **至少 3–5 轮**；
  - 报告 **中位数（Median）+ 四分位距/全范围 `[min, max]`**；延迟类微基准与隔离实验额外报告 **$p_{50} / p_{95} / p_{99}$ 尾延迟**。
- **核心指标体系**：
  - **内存四元组**：Host 总物理内存 PFN 并集（MiB）、文件缓存 PFN 并集（MiB）、`cgroup v2 memory.peak`（MiB）、内存时间积分（`GiB·s`）；
  - **性能与效率**：`start` / `snapshot`（含阶段拆解）/ `fork` 就绪时延、工具累计墙钟与 $p_{99}$、状态管理开销占比（借鉴 DeltaBox）、宿主机总 CPU（包含 KSM/DAMON/Broker/Storage 后台 CPU，**补齐当前仅测 Guest Tool CPU 的短板！**）；
  - **系统级收益**：固定内存墙下的 **OOM-free 最大并发沙箱数（Max Density）** 与 **有效 Rollout 吞吐（Trajectories/hour）**。

---

### §E.1 跨领域端到端宏基准 × 多样化 Rollout 策略（EQ1：原 E.1 & E.2 合并）
- **核心问题**：跨软件工程、大文件/数据处理、运行期环境构建、ML 推理训练 4 大生态，以及跨 GRPO / BPO / TVCache / MCTS 主流 Rollout 范式，IDAX 相对所有强隔离外部系统基线（及容器参照下界）的端到端内存与延迟收益如何？
- **双层实验设计（避免 8 × 5 组合爆炸）**：
  - **Exp-1a（主矩阵：8 真实任务 × 各自最自然的真实生产 Rollout）**：
    - 8 个 Tier 1 任务自然覆盖全部主流 Rollout 形态：`xarray-6992` & `large-scale-text-editing`（Mode 2 BPO/Tree-GRPO）、`apache__logging-log4j2` & `hf-model-inference` & `mozilla__pdf.js-20957` & `train-fasttext`（Mode 1b Setup-Prefix GRPO，8 并发凸显运行期增量层）、`prettier-6604` & `reshard-c4-data`（Mode 3 Online TVCache 动态 TCG）；
    - **Baselines**：**B1 (Vanilla FC)**、**B2a (OBD-Preserve)**、**B2b (OBD-DAMON)**、**B2c (OBD+KSM)**、**B3 (VirtioFS-DAX)**、**B4 (TrEnv-X)**、**IDAX**，并叠加 **R1 (`Docker+OverlayFS` 内存下界虚线锚点)**（另在 `reshard-c4-data`/`log4j2`/`prettier` 附 **R2 `gVisor`** 工具耗时小表）；
  - **Exp-1b（控制变量 Rollout 切片：2 个反差代表任务 × 横向扫全部 4 种 Rollout）**：
    - 固定 **1 个基础热集主导任务（`xarray-6992`）+ 1 个运行期增量主导任务（`hf-model-inference` 或 `apache__logging-log4j2`）**，横向扫描 **Mode 1a (Cold GRPO) → Mode 1b (Setup-Prefix GRPO) → Mode 2 (BPO) → Mode 3/4 (Online TVCache / MCTS)**，对比 **B2a (OBD-Preserve)**、**B4 (TrEnv-X)**、**A1 (Static-DAX)**、**A2 (RAM-CoW-Only)**、**IDAX**；
- **核心展示**：
  - **Fig 1**：Exp-1a 8 任务分组柱状图——总物理 PFN 并集 & 文件缓存 PFN 并集（附 `Docker+OverlayFS` 虚线锚点，直观展现 IDAX 在强隔离下逼近容器内存密度，并在增量型任务大幅领先 B4 TrEnv-X / A1 Static-DAX）；
  - **Fig 2**：Exp-1a 8 任务执行效率拆解——工具墙钟、状态管理（snapshot/fork）开销占比、宿主机总 CPU（暴露 B2b DAMON 冷读雪崩、B2c KSM CPU 税、B3 VirtioFS-DAX 小文件 RPC 与 copy-up 代价）；
  - **Fig 3**：Exp-1b 控制变量 Rollout 切片图——内存时间积分（`GiB·s`）与状态开销随 Rollout 范式演进的变化曲线。

### §E.2 并发扩展性、单机饱和密度与集群吞吐（EQ2，原 E.3）
- **核心问题**：在真实公开到达 Trace（Azure/BurstGPT）与真实 Token 驱动 Think-Time 的多任务混部下，IDAX 能在固定物理内存墙内多支撑多少倍并发沙箱与 RL Rollout 吞吐？
- **实验设计（Exp-2，填补当前最大空白！）**：
  - **Exp-2a 并发度扩展曲线**：选取 `xarray-6992` 与 `hf-model-inference`，扫描并发数 $N = 1, 4, 8, 16, 32$，测量总 PFN、文件缓存 PFN、边际内存（$\Delta\text{PFN}/\Delta\text{VM}$）与 `fork` 扇出延迟；
  - **Exp-2b 固定内存墙饱和密度与吞吐（Mode 5：多任务混部 + 公开到达 Trace + Think-Time 扫描 `0s / 3-5s / 10-20s`）**：
    - 设定严格物理内存上限（如宿主机或 cgroup 硬上限 **32 GiB / 64 GiB**，禁用 Swap 或记录 OOM 界线）；
    - 多任务混部流（`xarray` + `hf-model-inference` + `reshard-c4-data` + `log4j2`，并做静态/增量比例 `100:0 / 50:50 / 0:100` 敏感性扫描），对比 **B1 (Vanilla FC)**、**B2a (OBD-Preserve)**、**B2b (OBD-DAMON)**、**B2c (OBD+KSM)**、**B3 (VirtioFS-DAX)**、**IDAX**（附 **R1 Docker** 锚点）；
    - 测量：**OOM-free 最大并发沙箱数**、**有效 Rollout 吞吐（trajectories/hour）**、**工具调用 $p_{99}$ 延迟**与 **宿主机总 CPU 利用率**；
  - **核心展示**：**Fig 4** 双子图——(a) 并发数 $N$ vs 物理内存/边际内存曲线；(b) 固定内存墙下各系统的“吞吐–尾延迟（Throughput vs $p_{99}$）”帕累托前沿曲线。

### §E.3 多代长链演化、空间收敛与共享权衡（EQ3，原 E.4）
- **核心问题**：在多代迭代覆写、剪枝回溯与缓存淘汰下，IDAX 能否同时做到存储/共享页空间有界、突破 256 槽位硬上限，且不破坏老/新兄弟热页共享？
- **实验设计（Exp-3）**：
  - **Exp-3a 真实任务长链演化**：在 **Mode 4 MCTS/Beam Search**（10–12 代）与 **`caffe-cifar-10`**（多阶段编译+迭代训练 checkpoint）上运行，追踪每代 native 磁盘、正文共享 PFN、整机 PFN（明确拆分 RAM 祖先链）、capture/compact/GC 延迟；
  - **Exp-3b 受控长链与共享权衡（保留并升级现有 F2/F3/F4）**：
    - 12 代小残余钉死收敛对比（`GC-off` vs `GC-only` vs `IDAX Selective`）；
    - 老/新兄弟共存热页重复对比（`IDAX Selective` vs **`A3 Full-Suffix Compaction`**，展示 `0 vs 64 MiB` 与 `1,427×` 写放大）；
    - 300 代超长链槽位有界压测；
  - **核心展示**：**Fig 5** 多代演化双曲线——左图真实 MCTS/Caffe + 12 代收敛曲线，右图 Selective vs Full-Suffix 的共存热页重复与拷贝量柱状对比。

### §E.4 机制微基准、逐步消融、隔离性与参数敏感性（EQ4，原 E.5）
直接对标 **RASK (FAST '26)** 与 **AgileLog (SOSP '26)** 的深度剖析：
- **Exp-4a 端到端逐步消融（整合 A1/A2/A3 自身消融对照组）**：
  - 在 2 个代表任务（`xarray` + `hf-model-inference`）上，从 **B2a OverlayBD** 逐项叠加展示每项核心机制与次要工程优化的净贡献：
    1. `OverlayBD (B2a)`
    2. `+ Static Base DAX (A1)`
    3. `+ In-Place Sealing & Incremental Radix (A2: RAM-CoW-Only, 无 handoff/zeroed)`
    4. `+ Active Cursor Handoff & Explicit ZERO`
    5. `+ Dual-Window (Short Read + Compact mmap)`
    6. `+ Selective Compaction & NativeBlockGC (vs A3 Full-Suffix)`
    7. `+ In-Process Rust Broker & Staged Prefault (完整 IDAX)`
- **Exp-4b 核心机制微基准（M1–M3 + KSM 收敛解剖）**：
  - 页级写时私有化 vs OverlayFS 整文件 copy-up（M1）；
  - 活跃游标 $O(\text{active})$ vs 全盘扫描（M2 / 原 K1）；
  - 紧凑 `mmap` 元数据压缩与短期 `read` 窗口权衡（M3 / 原 K2）；
  - **KSM 收敛时间剖面**：绘制 `t = 0..120 s` 内 IDAX 与 `B2c OBD+KSM (default / aggressive)` 的宿主机物理内存与 `ksmd` CPU 曲线。
- **Exp-4c 多分支性能隔离评估（M6，借鉴 AgileLog）**：
  - 8 并发子沙箱中引入 1–2 个高强度写/编译“噪点兄弟”，测量其余正常兄弟沙箱的工具延迟 CDF（$p_{50}/p_{99}$）。
- **Exp-4d 关键参数敏感性分析（M5，借鉴 RASK）**：
  - 逐项扫描 `IDAX_SHORT_READ_MAX`、`IDAX_COMPACT_MIN_LIVENESS`、`IDAX_COMPACT_MAX_SOURCES`、`IDAX_RESTORE_PREFAULT_BYTES`，证明默认阈值处于宽广稳健甜点区。
- **核心展示**：**Fig 6**（逐步消融图）、**Fig 7**（KSM 时间收敛曲线 + 兄弟性能隔离 CDF）、**Fig 8**（4 子图参数敏感性扫描）。

### §E.5 正确性、崩溃一致性、跨 VMM 通用性与真连 LLM 核验（EQ5，原 E.6 + Live-LLM）
- **Exp-5a 正确性、共享铁证与故障注入**：逐页 `offset → GPA → HVA → Host PFN` 四元组铁证、写隔离与真实 `vmsplice` GUP pin（C1–C3）、静止态三条件显式 `ZERO` 拦截并发复用竞态（P3）、10 处提交中断边界崩溃恢复 + KASAN/KCSAN 零告警 + 逐字节一致与零残留。
- **Exp-5b 跨 VMM 通用性验证（QEMU/KVM `idaxfs` vs Firecracker `IDAX_sandbox`）**：汇总独立 `idaxfs` 18 场景矩阵（QEMU 8.2.2，PFN −11%–43%、文件缓存 −51%–80%、restore −14%–36%），证明机制不绑定特定 VMM。
- **Exp-5c 真连 LLM 小规模在线核验（Live-LLM Sanity Check）**：选取 1–2 个任务真实接入 DeepSeek / 本地 vLLM 跑 1 组 8 并发实时 GRPO/MCTS，验证离线确定性回放与真实在线运行的内存收益及快照开销占比高度一致。

---

## 6. 论文图表规划总表（一图一论点）

| 图/表编号 | 对应实验 | 呈现形式 | 一句话核心论点（Takeaway） |
| :---: | :---: | :--- | :--- |
| **Table 1** | §E.0 | Workload & 公开轨迹 Provenance 总表 | 展示 8+3 跨领域真实任务、公开轨迹库来源与 5 类真实 Rollout 规格 |
| **Fig 1** | Exp-1a | 8 任务分组柱状图（内存 + Docker 虚线锚点） | 跨 4 类生态，IDAX 相对所有强隔离外部基线大幅省内存并逼近容器下界，在增量任务上大幅领先 TrEnv-X / Static-DAX |
| **Fig 2** | Exp-1a | 8 任务时延与宿主机 CPU 拆解图 | IDAX 保持工具延迟持平、加速快照与晚期分叉，避免 DAMON 冷读雪崩、KSM CPU 税与 VirtioFS 小文件 RPC 开销 |
| **Fig 3** | Exp-1b | 2 锚点任务 × 4 Rollout 切片对比图 | 控制任务变量，直观展示从 Cold GRPO 到 Setup-Prefix / BPO / TVCache / MCTS 增量共享优势的持续扩大 |
| **Fig 4** | Exp-2 | 并发扩展曲线 + 内存墙吞吐/尾延迟帕累托图 | 在公开到达 Trace 与真实 Think-Time 下，IDAX 显著提升单机 OOM-free 并发密度与 RL Rollout 吞吐 |
| **Fig 5** | Exp-3 | 多代收敛曲线 + 选择性合并对比 | 真实 MCTS/Caffe 与 12/300 代链下 native 空间与正文 PFN 水平收敛，且避免全后缀合并的共享撕裂与 1,427× 写放大 |
| **Fig 6** | Exp-4a | 逐步消融拆解图（含 A1/A2/A3） | 精准拆解原位封层、交接+显式 ZERO、双窗口、选择性合并与进程内 Rust Broker 的独立净贡献 |
| **Fig 7** | Exp-4b/c | KSM 时间收敛曲线 + 隔离 CDF | 实证 KSM 在短生命周期 rollout 来不及收敛且耗 CPU；IDAX 具备强兄弟性能隔离 |
| **Fig 8** | Exp-4d | 4 参数敏感性扫描子图 | 证明 IDAX 默认阈值处于宽广稳健区间，无须针对单任务精细调参 |
| **Table 2** | Exp-5 | 正确性、跨 VMM 与 Live-LLM 核验摘要表 | 汇总逐页 PFN 铁证、GUP pin、10 崩溃边界、QEMU/Firecracker 通用性与真连 LLM 一致性核验 |

---

## 7. 分阶段工程落地路线图

为保证研发节奏可控、尽早产出关键数据，建议按以下四个阶段结合初版任务整合计划（Git `e3e75654`） 与现有 [`IDAX_sandbox/scripts/paper_eval/`](../../../../IDAX_sandbox/scripts/paper_eval) 渐进实施：

### Phase 1（P0，最优先）：整合真实多轨迹 Workload 库与补齐外部强 Baseline
1. **按初版任务整合计划整合全部 18 项任务至 `evaluation/workloads/`**（先保质完成 3 项已测任务迁移 + Tier 1 核心 6 项，全部从公开多轨迹库真实采样、严禁编造分支树）；
2. **补齐核心外部 Baseline 与消融开关**：
   - 外部系统：**`B3 VirtioFS-DAX + OverlayFS`**（基于 `idaxfs/` QEMU 8.2.2 + `virtiofsd`）、**`B4 TrEnv-X`**（接入增量对比）、**`B1 Vanilla Firecracker Snapshot`** 与 **`R1 Docker+OverlayFS` 内存锚点**；
   - 同栈变体与消融：**`B2b OBD+DAMON`**、**`B2c OBD+KSM`** 与 **`A1 Static-DAX` (`IDAX_INCREMENTAL_SEAL=off`)**。

### Phase 2（P0/P1）：升级通用 DAG/Tree Rollout Engine、公开到达 Trace 与 Think-Time 注入器
1. **统一 `RolloutEngine` 读取 `evaluation/workloads/<task_id>/topologies/`**：驱动 **Mode 1a/1b (GRPO)**、**Mode 2 (BPO)**、**Mode 3 (Online TVCache + LRU 驱逐)**、**Mode 4 (MCTS/Beam Search)**，支持分支异步完成即销毁；
2. **接入公开生产到达 Trace（Azure/BurstGPT）与 Token 驱动 `ThinkTimeInjector`**：精确记录“有效工具执行时间”与“Think Time”分离账本。

### Phase 3（P1）：单机饱和密度压测（Bare-Metal / 内存墙）与真实多代 MCTS
1. 在物理机直测（或大内存宿主 + cgroup 固定内存墙 `32/64 GiB`）上完成 **Exp-2 并发扩展与多任务混部饱和吞吐实验**（Mode 5 + Think-Time 扫描）；
2. 在真实 `caffe-cifar-10` 与真实任务 MCTS 上完成 **Exp-3a 真实多代演化**，并透明拆分 native 文件层收敛与增量 RAM 祖先链。

### Phase 4（P1/P2）：微基准、敏感性扫描、Live-LLM 核验与图表自动化
1. 完成 **Exp-4** 的逐步消融（A1/A2/A3）、4 项参数敏感性扫描、兄弟性能隔离（M6）与 KSM 时间收敛剖面；
2. 完成 **Exp-5c** 1–2 个任务的真连 LLM 在线 Sanity Check，并将所有主实验补齐至 **3–5 轮交替反序**，脚本化导出全部 CSV 与矢量图。

---

## 8. 审稿防踩坑清单（Fairness & Anti-Pitfall Checklist）

在执行与撰写 Evaluation 时，务必逐条自查以下 8 个高频审稿雷区：

- [ ] **绝不只与自身变体或单一系统对比**：主对比必须包含独立外部强相关系统（`VirtioFS-DAX`、`TrEnv-X`、`Vanilla Firecracker`）与 `Docker+OverlayFS` 内存下界锚点；`Static-DAX`/`RAM-CoW-Only`/`Full-Suffix` 明确归入消融（§E.4）。
- [ ] **绝不手工编造或脚本伪造 Rollout 分支树**：分支树与公共前缀必须从同一任务的公开真实多轨迹库抽取并完整留存 `provenance.json`；公开库仅存单条轨迹的任务必须透明标注，严禁伪造多分支。
- [ ] **绝不只报 Guest Tool CPU 而漏报宿主机总 CPU**：必须同时记录 VMM、Storage Backend、Broker、`virtiofsd`、KSM (`ksmd`)、DAMON (`kdamond`) 的全部宿主机 CPU 消耗。
- [ ] **绝不把“静态基础层共享的收益”与“增量封层共享的收益”混为一谈**：必须通过 **IDAX vs B4 TrEnv-X / A1 Static-DAX** 在运行期新增热点（JDK / 模型权重 / 数据集 / 构建产物）的任务上单独标定增量层的净贡献。
- [ ] **绝不在零 Think Time 下宣称击败 KSM / DAMON**：KSM 与 DAMON 的对比必须在**包含真实 Think-Time（及 0s / 3-5s / 10-20s 扫描）的场景**中实测。
- [ ] **绝不虚构饱和密度或线性外推**：饱和密度（最大并发沙箱数）必须通过真实触顶固定内存墙实测得出，不凭 `N=7` 内存比线性外推 `N=64`。
- [ ] **绝不混淆 native 文件层收敛与 RAM 快照祖先链**：多代演化实验中继续保持诚实双账本（native 磁盘/正文 PFN 彻底水平收敛，RAM 祖先链增长单独拆列并在 Limitations 中坦诚说明）。
- [ ] **绝不跨安全隔离模型做不公平胜负比较**：`Docker+OverlayFS` 与 `gVisor` 明确标注为跨隔离参照锚点，DeltaBox 归入 Related Work 定性讨论。
