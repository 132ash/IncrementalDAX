# Agent 沙箱候选 Workload 调研清单

> 这份调研记录反映选型时的任务范围。当前输入与验证器以[任务库](../../../../evaluation/workloads/README.md)为准。四路评测只覆盖 Xarray、HF 推理和 C4 重分片，见[实测结果](../../results/FAIR-RESULTS.md)。

> 本文件整理自前期 Notion 应用调研数据库，汇总了 **18 个真实 Agent 任务**（包含 **3 个已集成** 的 `moti Exp3` 代码修复任务，以及 **15 个新增候选** 任务），覆盖软件工程代码修复、环境构建与修复、大规模数据处理、机器学习训练与推理服务、源码/编译器构建等多元场景，供后续 Evaluation 工作负载选型参考。

---

## 1. 调研分布概览

| 维度 | 分类与数量统计（共 18 项） |
| :--- | :--- |
| **当前状态** | 已集成（`IncrementalDAX_moti Exp3`）：**3 项**；新增候选（待构建/profiling）：**15 项** |
| **Benchmark 来源** | Terminal-Bench 2.1：**10 项**；SWE-bench / SWE-bench Verified / SWE-PolyBench：**5 项**；RepoLaunch：**2 项**；EnvBench (JVM)：**1 项** |
| **主要任务类型** | Bug Fix / 代码优化：**5 项**；环境搭建/修复与构建：**6 项**；数据处理 / 大文件编辑：**3 项**；ML 训练 / 模型推理服务：**3 项**；编程与编译：**1 项** |
| **编程语言生态** | Python（含 Cython/Shell）：**9 项**；C/C++（含 CMake/OCaml/Coq/Rust）：**5 项**；JavaScript / TypeScript / Node.js：**2 项**；Java (JVM)：**1 项**；Vim / Ex：**1 项** |

---

## 2. 有序总览表（18 项全量速查）

> 排序原则：**已集成基线任务（#1–#3）** → **明确标注优先级的新增候选（#4–#9，P0 及优先级 1–5）** → **含 AgentENV Issue #281 实测缓存参考的候选（#10–#13，按 Guest Cached 降序）** → **大型构建/训练 T1 轨迹候选（#14–#16）** → **SWE-bench Verified 补充候选（#17–#18）**。

| # | 分组 / 优先级 | 任务 ID | Benchmark | 任务类型 | 编程语言 | 文件系统工作负载特征 | 关键规模 / 参考数据 | 链接 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | 已集成 | `pydata__xarray-6992` | SWE-bench | Bug Fix | Python | Mixed（源码读取、修改、测试） | 已在 `moti Exp3` / `idaxfs` / `IDAX_sandbox` 集成 | [Repo](https://github.com/pydata/xarray) · [Task](https://github.com/pydata/xarray/pull/6992) |
| 2 | 已集成 | `prettier__prettier-6604` | SWE-PolyBench | Bug Fix | JavaScript / TypeScript | Mixed（源码读取、修改、测试） | 已在 `moti Exp3` / `idaxfs` / `IDAX_sandbox` 集成 | [Repo](https://github.com/prettier/prettier) · [Task](https://github.com/prettier/prettier/pull/6604) |
| 3 | 已集成 | `sphinx-doc__sphinx-7590` | SWE-bench | Feature / Bug Fix | Python | Mixed（源码读取、解析、修改、测试） | 已在 `moti Exp3` / `idaxfs` / `IDAX_sandbox` 集成 | [Repo](https://github.com/sphinx-doc/sphinx) · [Task](https://github.com/sphinx-doc/sphinx/pull/7590) |
| 4 | **P0** | `large-scale-text-editing` | Terminal-Bench 2.1 | Large-scale File Processing | Vim / Ex Commands | 大文件读写、文本扫描、修改与比较 | 100 万行 CSV；T1 成功轨迹 ~34 步 | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/large-scale-text-editing) |
| 5 | **优先级 1** | `reshard-c4-data` | Terminal-Bench 2.1 | Data Processing / 文件重分片与恢复 | Python / Shell | Mixed（共享输入读取、目录遍历、重分片写入、全量哈希校验） | 9,898 文件、~780 MiB 输入；36 次调用（27 bash + 9 write） | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/reshard-c4-data) |
| 6 | **优先级 2** | `apache__logging-log4j2@204d8251...` | EnvBench (JVM) | Environment Repair / JDK 配置与 Maven 编译 | Java / Shell | Mixed（JDK、JAR、Maven 插件及源码读取，依赖缓存与 `target` 写入） | 9 次 Agent 命令 + 1 条初始化；安装 Java 17 并编译 | [Repo](https://github.com/apache/logging-log4j2) · [Task](https://huggingface.co/datasets/JetBrains-Research/EnvBench-trajectories/blob/4ffd02bed0f39fd87bffe3be7edf2440aba16cd1/jvm/bash_agent-4o/trajectories/apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415.jsonl) |
| 7 | **优先级 3** | `hf-model-inference` | Terminal-Bench 2.1 | ML Service / CPU 模型下载、加载与 API 部署 | Python / Shell | Mixed（模型与依赖下载写入、权重和库读取、后台服务与日志写入） | `model.safetensors` ~255 MiB；11 次调用（8 bash + 3 write） | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/hf-model-inference) |
| 8 | **优先级 4** | `mozilla__pdf.js-20957` | RepoLaunch | Environment Setup / JS 构建与 CLI 测试 | JavaScript / Node.js | Mixed（Node 依赖树与源码读取、模块查找、转译与测试构建产物写入） | `setup.log` 5 条命令；1,127 specs | [Repo](https://github.com/mozilla/pdf.js) · [Task](https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/linux_tasks/js/playground/mozilla__pdf.js-20957) |
| 9 | **优先级 5** | `duckdb__duckdb-23413` | RepoLaunch | Environment Setup / C++ 原生构建与测试 | C++ / CMake / Shell | Mixed（工具链、头文件、源码与测试数据读取，对象文件/可执行文件/报告写入） | `setup.log` 11 条命令；2 路并行编译，4,518 pass / 1 fail | [Repo](https://github.com/duckdb/duckdb) · [Task](https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/adjacent_commit_run_examples/cpp/playground/duckdb__duckdb-23413) |
| 10 | Issue #281 | `train-fasttext` | Terminal-Bench 2.1 | Model Training / Data Processing | Python | Mixed（大量数据读取、预处理、模型文件写入） | AgentENV Guest Cached **598.9 MiB**，~114.75s（Yelp Parquet） | [Repo](https://github.com/harbor-framework/terminal-bench-2) · [Task](https://github.com/harbor-framework/terminal-bench-2/tree/main/train-fasttext) |
| 11 | Issue #281 | `count-dataset-tokens` | Terminal-Bench 2.1 | Data Processing / Tokenization | Python | Read-heavy / Mixed（运行期数据与模型下载、依赖读取、文本处理） | AgentENV Guest Cached **380.8 MiB**，~75.59s（运行期下载） | [Repo](https://github.com/harbor-framework/terminal-bench-2) · [Task](https://github.com/harbor-framework/terminal-bench-2/tree/main/count-dataset-tokens) |
| 12 | Issue #281 | `write-compressor` | Terminal-Bench 2.1 | Programming / Compilation | C / Rust | Mixed（读取输入、编译程序、写入压缩结果） | AgentENV Guest Cached **238.1 MiB**，~54.71s | [Repo](https://github.com/harbor-framework/terminal-bench-2) · [Task](https://github.com/harbor-framework/terminal-bench-2/tree/main/write-compressor) |
| 13 | Issue #281 | `build-cython-ext` | Terminal-Bench 2.1 | Build / Dependency Fix | Python / Cython / C | Mixed（依赖读取、源码编译、生成扩展文件） | AgentENV Guest Cached **186.5 MiB**，~95.95s | [Repo](https://github.com/SPOCKnots/pyknotid) · [Task](https://github.com/harbor-framework/terminal-bench-2/tree/main/build-cython-ext) |
| 14 | T1 优先 | `caffe-cifar-10` | Terminal-Bench 2.1 | Software Build / ML Training | C++ / Python / Shell | 源码构建、依赖读取、训练数据读取、模型与日志写入 | T1 成功轨迹 ~500 回合（构建 Caffe + 训练 500 iter） | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/caffe-cifar-10) |
| 15 | T1 候选 | `build-pov-ray` | Terminal-Bench 2.1 | Source Build / Rendering | C / C++ / Shell | 源码归档读取、编译中间文件写入、可执行文件安装、渲染输入输出 | T1 成功轨迹 ~66 回合 | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/build-pov-ray) |
| 16 | T1 候选 | `compile-compcert` | Terminal-Bench 2.1 | Compiler Build | OCaml / Coq / C | 源码树读取、工具链读取、编译中间产物写入 | T1 成功轨迹 ~34 回合 | [Repo](https://github.com/harbor-framework/terminal-bench-2-1) · [Task](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/compile-compcert) |
| 17 | SWE 补充 | `django__django-16819` | SWE-bench Verified | Code Optimization / Migration Operations | Python | 大型代码仓库读取、ORM/迁移模块访问、测试执行与源码修改 | 公开 Qwen3-30B `trajectory.json`（Django 5.0） | [Repo](https://github.com/django/django) · [Task](https://github.com/django/django/issues/16819) |
| 18 | SWE 补充 | `matplotlib__matplotlib-24177` | SWE-bench Verified | Bug Fix | Python | Mixed（源码读取、图形计算、测试） | DeltaBox 科学计算类参考项目 | [Repo](https://github.com/matplotlib/matplotlib) · [Task](https://github.com/matplotlib/matplotlib/pull/24177) |

---

## 3. 分类详情与完整调研备注

### 3.1 已集成基线任务（`IncrementalDAX_moti Exp3`）

#### #1 `pydata__xarray-6992`
- **Benchmark / 来源**：SWE-bench · `IncrementalDAX_moti Exp3`
- **任务类型 / 语言**：Bug Fix · Python
- **链接**：Repo <https://github.com/pydata/xarray> ｜ Task <https://github.com/pydata/xarray/pull/6992>
- **描述**：修复 `set_index` / `reset_index` 的行为兼容性问题。
- **文件系统工作负载类型**：Mixed（源码读取、修改、测试）

#### #2 `prettier__prettier-6604`
- **Benchmark / 来源**：SWE-PolyBench · `IncrementalDAX_moti Exp3`
- **任务类型 / 语言**：Bug Fix · JavaScript / TypeScript
- **链接**：Repo <https://github.com/prettier/prettier> ｜ Task <https://github.com/prettier/prettier/pull/6604>
- **描述**：修复 TypeScript 类型表达式中双层括号被错误移除的问题。
- **文件系统工作负载类型**：Mixed（源码读取、修改、测试）

#### #3 `sphinx-doc__sphinx-7590`
- **Benchmark / 来源**：SWE-bench · `IncrementalDAX_moti Exp3`
- **任务类型 / 语言**：Feature / Bug Fix · Python
- **链接**：Repo <https://github.com/sphinx-doc/sphinx> ｜ Task <https://github.com/sphinx-doc/sphinx/pull/7590>
- **描述**：修复并扩展 C++ 域解析器对用户定义字面量表达式的支持。
- **文件系统工作负载类型**：Mixed（源码读取、解析、修改、测试）

---

### 3.2 高优先级新增候选（已标定优先级 P0 / 1–5）

#### #4 `large-scale-text-editing`（P0）
- **Benchmark / 来源**：Terminal-Bench 2.1 · T1 公开轨迹集
- **任务类型 / 语言**：Large-scale File Processing · Vim / Ex Commands
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/large-scale-text-editing>
- **描述**：将包含 100 万行的 `input.csv` 转换为与 `expected.csv` 完全一致的结果，要求使用 Vim 宏完成编辑。
- **文件系统工作负载类型**：大文件读写、文本扫描、文件内容修改与比较
- **调研备注**：
  - 优先级：**P0**。任务明确涉及 100 万行 CSV；公开 T1 数据集有对应轨迹，记录约 34 个步骤的成功运行。文件实际字节数仍需测量，是本批最直接的大文件处理候选。
  - **推荐理由**：不需要通过安装很多依赖来制造文件系统压力，而是直接操作大型数据文件；可观察读写过程中的页面缓存变化，以及同一份输入文件被多个 Sandbox 重复访问时的共享效果。

#### #5 `reshard-c4-data`（优先级 1）
- **Benchmark / 来源**：Terminal-Bench 2.1 官方任务；Lottolabs 公开 Qwen3.8-27B xhigh 轨迹；按文件访问特征独立筛选
- **任务类型 / 语言**：Data Processing / 文件重分片与恢复 · Python / Shell
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/reshard-c4-data>
- **描述**：编写压缩／重分片与恢复脚本，将 C4 样本目录重新组织为受文件数量和大小限制的目录结构，并验证恢复后的文件结构与内容。原始轨迹记录 9,898 个文件、约 780 MiB 输入目录。
- **文件系统工作负载类型**：Mixed（共享输入读取、目录遍历、重分片与恢复写入、全量哈希校验）
- **调研备注**：
  - 优先级 1。36 次工具调用（27 bash ＋ 9 write），发布者判定通过。
  - 原轨迹输入目录 `818,001,941 bytes`，不能直接当作访问量或共享页面数。
  - 适合观察多实例共同输入与私有输出的差异。需转换工具格式并固化数据版本／哈希；`cpu-15` 尚未构建、重放或 profiling。

#### #6 `apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415`（优先级 2）
- **Benchmark / 来源**：EnvBench（JVM）· JetBrains Research EnvBench 公开 JVM `bash_agent-4o` 原始轨迹（dataset revision `4ffd02bed0f39fd87bffe3be7edf2440aba16cd1`）
- **任务类型 / 语言**：Environment Repair / JDK 配置与 Maven 编译 · Java / Shell
- **链接**：Repo <https://github.com/apache/logging-log4j2> ｜ Task <https://huggingface.co/datasets/JetBrains-Research/EnvBench-trajectories/blob/4ffd02bed0f39fd87bffe3be7edf2440aba16cd1/jvm/bash_agent-4o/trajectories/apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415.jsonl>
- **描述**：为指定 Log4j2 仓库快照修复 Java 构建环境。原始 Agent 轨迹先执行 Maven 编译失败，随后安装并切换至 Java 17.0.14-zulu，再执行 `mvn compile -DskipTests -B` 成功。
- **文件系统工作负载类型**：Mixed（JDK、JAR、Maven 插件及源码读取，依赖缓存与 `target` 构建产物写入）
- **调研备注**：
  - 优先级 2。9 次 Agent 命令动作，另有 1 条环境初始化命令（命令历史合计 10 条）。
  - 最终编译退出码 0，但使用 `-DskipTests`，不能称为测试通过。
  - 适合比较共同 JDK／依赖与私有 `target` 产物。需保留 SDKMAN 会话环境并固化依赖；`cpu-15` 未构建或重放。

#### #7 `hf-model-inference`（优先级 3）
- **Benchmark / 来源**：Terminal-Bench 2.1 官方任务；Lottolabs 公开 Qwen3.8-27B xhigh 轨迹；DistilBERT SST-2 公开模型元数据
- **任务类型 / 语言**：ML Service / CPU 模型下载、加载与 API 部署 · Python / Shell
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/hf-model-inference>
- **描述**：下载 DistilBERT SST-2 情感分类模型，保存到本地目录，编写并在后台启动 Flask 服务，通过 `/sentiment` 接口完成推理与输入校验。环境使用 CPU PyTorch，无需 GPU。
- **文件系统工作负载类型**：Mixed（模型与依赖下载写入、权重和 Python 库读取、后台服务与日志写入）
- **调研备注**：
  - 优先级 3。11 次工具调用（8 bash ＋ 3 write），发布者判定通过。
  - `model.safetensors` 为 `267,832,558 bytes`（约 255 MiB）；原轨迹下载多个权重格式，不能把总下载体积算作推理热工作集。
  - 需固定模型 revision、映射硬编码 IP／PID 并管理后台服务。`cpu-15` 未试跑；文件映射和私有内存比例待测。

#### #8 `mozilla__pdf.js-20957`（优先级 4）
- **Benchmark / 来源**：RepoLaunch（环境构建与验证工作流）· Microsoft RepoLaunch；`SWE-bench-Live/RepoLaunch-trajectory-archive`（`linux_tasks/js/playground/mozilla__pdf.js-20957`）
- **任务类型 / 语言**：Environment Setup / JavaScript 构建与 CLI 测试 · JavaScript / Node.js
- **链接**：Repo <https://github.com/mozilla/pdf.js> ｜ Task <https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/linux_tasks/js/playground/mozilla__pdf.js-20957>
- **描述**：在固定 PDF.js 仓库快照上执行 `npm ci`、读取构建配置并运行 `gulp unittestcli`，完成 Node.js 环境搭建与 CLI 测试验证。选用的是公开构建轨迹，不是完整 PR 修复轨迹。
- **文件系统工作负载类型**：Mixed（Node 依赖树与源码读取、模块查找、转译与测试构建产物写入）
- **调研备注**：
  - 优先级 4，补充构建类覆盖。`setup.log` 的构建与验证阶段共 5 条 Agent 命令；该阶段报告 1,127 specs、0 failures、56 pending。
  - 另一个整理阶段结果含 11 fail，不能称整个样本全通过。需固定执行阶段与失败基线；实际热文件数、访问量和磁盘需求待测。`cpu-15` 未构建或重放。

#### #9 `duckdb__duckdb-23413`（优先级 5）
- **Benchmark / 来源**：RepoLaunch（环境构建与验证工作流）· Microsoft RepoLaunch；`SWE-bench-Live/RepoLaunch-trajectory-archive`（`adjacent_commit_run_examples/cpp/playground/duckdb__duckdb-23413`）
- **任务类型 / 语言**：Environment Setup / C++ 原生构建与测试 · C++ / CMake / Shell
- **链接**：Repo <https://github.com/duckdb/duckdb> ｜ Task <https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/adjacent_commit_run_examples/cpp/playground/duckdb__duckdb-23413>
- **描述**：在固定 DuckDB 仓库快照上配置 CMake／Ninja，以 2 路并行编译并运行单元测试和 JUnit 输出。用于研究原生构建的共同输入与每实例构建产物，非完整 PR 修复轨迹。
- **文件系统工作负载类型**：Mixed（工具链、头文件、源码与测试数据读取，对象文件、可执行文件和测试报告写入）
- **调研备注**：
  - 优先级 5，构建开销较高。`setup.log` 的构建与验证阶段共 11 条 Agent 命令，原构建限制为 2 路并行。
  - 公开整理结果为 4,518 pass、1 fail，应保留失败基线。
  - 适合区分共享文件输入、私有对象文件与编译器内存；需预留构建磁盘空间。`cpu-15` 未构建、重放或 profiling。

---

### 3.3 含 AgentENV Issue #281 实测缓存参考的候选

> **统一口径提醒**：AgentENV Issue #281 中的 `Guest Cached` 数值来自原 DAMON 配置下的单次运行，可作为初筛依据，但**不能直接等价为可共享的 Host Memory**。

#### #10 `train-fasttext`
- **Benchmark / 来源**：Terminal-Bench 2.1 · AgentENV Issue #281（公开实验记录）
- **任务类型 / 语言**：Model Training / Data Processing · Python
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2> ｜ Task <https://github.com/harbor-framework/terminal-bench-2/tree/main/train-fasttext>
- **描述**：使用 Yelp 评论数据集训练 FastText 文本分类模型，要求模型文件小于 150 MB 且达到指定准确率。
- **文件系统工作负载类型**：Mixed（大量数据读取、预处理、模型文件写入）
- **调研备注**：AgentENV 原配置 Guest Cached 为 **598.9 MiB**，执行约 **114.75s**；Dockerfile 在构建镜像时下载 Yelp Parquet 数据，适合优先检查实际镜像大小和文件工作集。

#### #11 `count-dataset-tokens`
- **Benchmark / 来源**：Terminal-Bench 2.1 · AgentENV Issue #281（公开实验记录）
- **任务类型 / 语言**：Data Processing / Tokenization · Python
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2> ｜ Task <https://github.com/harbor-framework/terminal-bench-2/tree/main/count-dataset-tokens>
- **描述**：使用 `Qwen2.5-1.5B-Instruct` Tokenizer 统计 HuggingFace OpenThoughts 数据集中特定领域文本的 Token 数量。
- **文件系统工作负载类型**：Read-heavy / Mixed（数据下载、模型依赖读取、文本处理）
- **调研备注**：
  - AgentENV 原配置 Guest Cached 为 **380.8 MiB**，执行约 **75.59s**；初始镜像较精简，任务运行时需要下载数据集与 Tokenizer，需特别关注联网和运行期缓存。
  - **推荐理由**：可对比镜像中已有的静态文件与**运行过程中新增的数据**对 DAX 共享的不同影响（契合 IncrementalDAX 增量封层共享的核心优势）。

#### #12 `write-compressor`
- **Benchmark / 来源**：Terminal-Bench 2.1 · AgentENV Issue #281（公开实验记录）
- **任务类型 / 语言**：Programming / Compilation · C / Rust（可自选实现语言）
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2> ｜ Task <https://github.com/harbor-framework/terminal-bench-2/tree/main/write-compressor>
- **描述**：根据提供的 C 语言解压器和原始文本，实现压缩数据生成，使输出文件满足大小限制并可被正确解压。
- **文件系统工作负载类型**：Mixed（读取输入、编译程序、写入压缩结果）
- **调研备注**：AgentENV 原配置 Guest Cached 为 **238.1 MiB**，执行约 **54.71s**；基础环境安装 GCC、Rust 等编译工具，但任务输入数据本身较小。适合观察编译工具链带来的文件访问和内存开销，是否体现 DAX 优势主要取决于运行时实际访问的基础环境页面。

#### #13 `build-cython-ext`
- **Benchmark / 来源**：Terminal-Bench 2.1 · AgentENV Issue #281（公开实验记录）
- **任务类型 / 语言**：Build / Dependency Fix · Python / Cython / C
- **链接**：Repo <https://github.com/SPOCKnots/pyknotid> ｜ Task <https://github.com/harbor-framework/terminal-bench-2/tree/main/build-cython-ext>
- **描述**：从源码编译并安装 Pyknotid 的 Cython 扩展，修复其与 NumPy 2.3.0 的兼容性问题。
- **文件系统工作负载类型**：Mixed（依赖读取、源码编译、生成扩展文件）
- **调研备注**：AgentENV 原配置 Guest Cached 为 **186.5 MiB**，执行约 **95.95s**；环境预装编译工具和 NumPy，任务需获取 Pyknotid 源码并生成编译产物。

---

### 3.4 大型构建与训练候选（T1 公开轨迹集）

#### #14 `caffe-cifar-10`
- **Benchmark / 来源**：Terminal-Bench 2.1 · T1 公开轨迹集
- **任务类型 / 语言**：Software Build / ML Training · C++ / Python / Shell
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/caffe-cifar-10>
- **描述**：从源码构建 BVLC Caffe 1.0.0，并训练 CIFAR-10 图像分类模型 500 次迭代。
- **文件系统工作负载类型**：源码构建、依赖读取、训练数据读取、模型与日志写入
- **调研备注**：
  - 官方任务要求克隆 Caffe、编译 CPU 版本、训练模型并保存 checkpoint。公开 T1 轨迹包含一条成功记录，约 500 个执行回合；重放前需确认下载和构建步骤是否能稳定复现。
  - **推荐理由**：结合了构建型和数据型 workload，源码、依赖、训练数据及模型产物可以分别分析，适合研究大型环境下的文件缓存与多实例共享。

#### #15 `build-pov-ray`
- **Benchmark / 来源**：Terminal-Bench 2.1 · T1 公开轨迹集
- **任务类型 / 语言**：Source Build / Rendering · C / C++ / Shell
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/build-pov-ray>
- **描述**：下载 POV-Ray 2.2 源码，解压、编译并安装，随后渲染指定场景进行验证。
- **文件系统工作负载类型**：源码归档读取、编译中间文件写入、可执行文件安装、渲染输入输出
- **调研备注**：
  - 公开 T1 轨迹有成功运行记录，约 66 个执行回合。源码下载和构建产物会产生可观的文件访问，但实际规模尚未测量。
  - **推荐理由**：接近真实构建工作流，适合观察编译过程中反复访问的只读工具链文件，以及大量新生成文件对缓存的影响。

#### #16 `compile-compcert`
- **Benchmark / 来源**：Terminal-Bench 2.1 · T1 公开轨迹集
- **任务类型 / 语言**：Compiler Build · OCaml / Coq / C
- **链接**：Repo <https://github.com/harbor-framework/terminal-bench-2-1> ｜ Task <https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/compile-compcert>
- **描述**：从源码构建 CompCert 3.13.1，并确保生成的 C 编译器能够正常调用。
- **文件系统工作负载类型**：源码树读取、工具链读取、编译中间产物写入
- **调研备注**：公开 T1 轨迹包含成功记录，约 34 个执行回合。适合观察编译器工具链文件的缓存占用；需确认源码、依赖和编译产物是否全部位于同一可观测文件系统中。

---

### 3.5 SWE-bench Verified 代码修复补充候选

#### #17 `django__django-16819`
- **Benchmark / 来源**：SWE-bench Verified · 公开 SWE-bench 轨迹数据集
- **任务类型 / 语言**：Code Optimization / Migration Operations · Python
- **链接**：Repo <https://github.com/django/django> ｜ Task <https://github.com/django/django/issues/16819> ｜ Trajectory <https://huggingface.co/datasets/hngl/swebench-verified-sample-100-Qwen3-30B-eval/blob/main/django__django-16819__CbaXz2n/agent/trajectory.json>
- **描述**：减少 Django 数据库迁移优化过程中不必要的 `AddIndex` / `RemoveIndex` 操作。
- **文件系统工作负载类型**：大型代码仓库读取、ORM/迁移模块访问、测试执行与源码修改
- **调研备注**：公开轨迹记录了 Django 5.0 的版本与 base commit；可与同仓库其他版本任务（如 `#13023`）比较相似代码环境下的文件访问和共享潜力，但不应直接假设使用完全相同的镜像。

#### #18 `matplotlib__matplotlib-24177`
- **Benchmark / 来源**：SWE-bench Verified · DeltaBox（科学计算类项目参考）
- **任务类型 / 语言**：Bug Fix · Python
- **链接**：Repo <https://github.com/matplotlib/matplotlib> ｜ Task <https://github.com/matplotlib/matplotlib/pull/24177>
- **描述**：修复图形自动缩放时错误简化绘图路径，导致坐标轴范围计算不正确的问题。
- **文件系统工作负载类型**：Mixed（源码读取、图形计算、测试）
- **调研备注**：可关注 Matplotlib、NumPy 等依赖的加载及图形测试过程（具体文件工作集大小待 profiling）。与文本处理和 Web 框架任务不同，适合补充科学计算/图形库生态多样性。
