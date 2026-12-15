# 候选任务试跑记录

> 这份调研记录反映选型时的任务范围。当前输入与验证器以[任务库](../../../../evaluation/workloads/README.md)为准。四路评测只覆盖 Xarray、HF 推理和 C4 重分片，见[实测结果](../../results/FAIR-RESULTS.md)。

## 1. 工作负载分类

| 大类                               | 大类workload特征                                             | #    | 任务 ID                               | 来源benchmark                     | repo                                                         | 任务链接                                                     | 任务描述（演化特征）                                         | 任务规模（关键证据）                                         |
| ---------------------------------- | ------------------------------------------------------------ | ---- | ------------------------------------- | --------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ | ------------------------------------------------------------ | ------------------------------------------------------------ |
| **类 1：读主导·密集小文件**        |                                                              |      |                                       |                                   |                                                              |                                                              |                                                              |                                                              |
| *（共 3 项）*                      | 基础镜像预置依赖树为主，海量小文件高频重复读 + 目录遍历，写占比极低；侧重基础层共享、按需索引与小文件元数据控制。 | 1    | `prettier__prettier-6604`             | SWE-PolyBench                     | [prettier/prettier](https://github.com/prettier/prettier)    | [PR #6604](https://github.com/prettier/prettier/pull/6604)   | 修复 TypeScript 括号格式化问题。Node.js/Jest 生态，海量 `node_modules` 小文件重复读 + 少量源码/快照修改。 | JS/TS 仓库，庞大 `node_modules` 依赖树，多轮源码读取与 Jest 测试验证。 |
|                                    |                                                              | 2    | `pydata__xarray-6992`                 | SWE-bench                         | [pydata/xarray](https://github.com/pydata/xarray)            | [PR #6992](https://github.com/pydata/xarray/pull/6992)       | 修复 Dataset 索引状态不一致问题。Python/pytest 生态，大型科学计算依赖（NumPy/Pandas）高频读取 + 少量源码修改。 | Python 科学计算仓库，重型依赖与共享库工作集，SWE-bench Verified（>4h 难度档）。 |
|                                    |                                                              | 3    | `sphinx-doc__sphinx-7590`             | SWE-bench                         | [sphinx-doc/sphinx](https://github.com/sphinx-doc/sphinx)    | [PR #7590](https://github.com/sphinx-doc/sphinx/pull/7590)   | 扩展 C++ 域解析器对自定义字面量的支持。Python/pytest 生态，密集小源码文件读取 + 轻量源码/文档构建写。 | Python 文档构建仓库，密集小文件源码树，SWE-bench Verified（>4h 难度档）。 |
| **类 2：运行期构建与依赖演化**     |                                                              |      |                                       |                                   |                                                              |                                                              |                                                              |                                                              |
| *（共 3 项）*                      | 运行中途安装依赖或反复编译生成 `.o`/`.so`/`.class`/`node_modules`，伴随密集文件增删与后续重读；侧重增量封层与回收。 | 4    | `build-cython-ext`                    | Terminal-Bench 2.1                | [SPOCKnots/pyknotid](https://github.com/SPOCKnots/pyknotid)  | [build-cython-ext](https://github.com/harbor-framework/terminal-bench-2/tree/main/build-cython-ext) | 编译安装 Pyknotid Cython 扩展并修复 NumPy 2.3 兼容。多轮“改源码 → 编译 `.c`/`.o`/`.so` → pytest”迭代构建。 | 公开轨迹 83 步（bash/read/write），涉及源码克隆、C/Cython 编译产物生成与扩展测试。 |
|                                    |                                                              | 5    | `mozilla__pdf.js-20957`               | RepoLaunch                        | [mozilla/pdf.js](https://github.com/mozilla/pdf.js)          | [pdf.js-20957](https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/linux_tasks/js/playground/mozilla__pdf.js-20957) | 执行 `npm ci` 搭建环境并运行 `gulp unittestcli`。运行期批量写入整棵 `node_modules` 后多次模块读取。 | 公开构建轨迹 5 条 Agent 命令，1,127 specs CLI 单元测试。     |
|                                    |                                                              | 6    | `apache__logging-log4j2`              | EnvBench（JVM）                   | [apache/logging-log4j2](https://github.com/apache/logging-log4j2) | [EnvBench trajectory](https://huggingface.co/datasets/JetBrains-Research/EnvBench-trajectories/blob/4ffd02bed0f39fd87bffe3be7edf2440aba16cd1/jvm/bash_agent-4o/trajectories/apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415.jsonl) | 安装切换 Java 17 并执行 Maven 多模块编译。运行期工具链安装 + JAR 读取 + `target/.class` 产物写出。 | 公开轨迹 10 条命令，多模块 Java/Maven 仓库（`mvn compile -DskipTests`）。 |
| **类 3：大数据批处理与大文件映射** |                                                              |      |                                       |                                   |                                                              |                                                              |                                                              |                                                              |
| *（共 4 项）*                      | 数百 MiB 级数据批量读写、大规模文件增删，或运行期下载大权重文件后只读 mmap；侧重大工作集共享与 mmap 窗口。 | 7    | `reshard-c4-data`                     | Terminal-Bench 2.1                | [terminal-bench-2-1](https://github.com/harbor-framework/terminal-bench-2-1) | [reshard-c4-data](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/reshard-c4-data) | 将 C4 样本目录压缩重分片并做解压恢复校验。大规模批量读写、万人级小文件增删与多轮脚本迭代。 | 公开轨迹 36 步；输入目录 9,898 个 JSONL 文件、约 780 MiB（818 MB），受限单文件 ≤15 MiB 重分片。 |
|                                    |                                                              | 8    | `hf-model-inference`                  | Terminal-Bench 2.1                | [terminal-bench-2-1](https://github.com/harbor-framework/terminal-bench-2-1) | [hf-model-inference](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/hf-model-inference) | 下载 DistilBERT 模型并启动 Flask CPU 推理服务。运行期下载大权重后经 `safetensors` 只读 mmap 加载 + 少量日志追加。 | 公开轨迹 11 步；`model.safetensors` 约 255 MiB（267.8 MB），CPU PyTorch 推理无需 GPU。 |
|                                    |                                                              | 9    | `large-scale-text-editing`            | Terminal-Bench 2.1                | [terminal-bench-2-1](https://github.com/harbor-framework/terminal-bench-2-1) | [large-scale-text-editing](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/large-scale-text-editing) | 用 Vim Ex 命令将百万行 CSV 转换为目标格式。整文件拷贝、整文件读入内存编辑后顺序写回（非原地局部覆写）。 | 公开轨迹 50 步；`input.csv` 与 `expected.csv` 各 100 万行。  |
|                                    |                                                              | 10   | `count-dataset-tokens`                | Terminal-Bench 2.1                | [terminal-bench-2](https://github.com/harbor-framework/terminal-bench-2) | [count-dataset-tokens](https://github.com/harbor-framework/terminal-bench-2/tree/main/count-dataset-tokens) | 安装 HuggingFace 依赖并用 Qwen2.5 Tokenizer 统计指定领域 Token 数。以运行期依赖/数据下载与文本扫描为主。 | 公开轨迹 16 步；OpenThoughts-1k-sample（1,000 行样例），输出单值计数结果。 |
| **类 4：随机访问与原地局部更新**   |                                                              |      |                                       |                                   |                                                              |                                                              |                                                              |                                                              |
| *（共 2 项）*                      | 单文件嵌入式大库（~500 MiB，免后台服务）上的随机页/块读 + 原地局部覆写 + WAL 追加；侧重页级 CoW 与选择性 Compaction。 | 11   | `dbt-incremental-late-arriving-sales` | Snowflake-Labs / data-eng-bench   | [Snowflake-Labs/data-eng-bench](https://github.com/Snowflake-Labs/data-eng-bench) | [dbt-incremental-late-arriving-sales](https://github.com/Snowflake-Labs/data-eng-bench/tree/main/tasks/dbt-incremental-late-arriving-sales) | 在本地 DuckDB 零售数仓构建迟到 POS 增量销售管道与 SCD2 版本追踪。列式块随机读 + 多轮 `dbt build` 增量块更新与 WAL。 | Harbor 原生 + pytest 校验；单文件 `retail.duckdb` 约 489 MB；官方配置 2 vCPU / 8 GiB RAM / 10 GiB 存储。 |
|                                    |                                                              | 12   | `SQLite_494`                          | BIRD-CRITIC-1.0-SQLite（SWE-SQL） | [bird-bench/BIRD-CRITIC-1](https://github.com/bird-bench/BIRD-CRITIC-1) | [bird-critic-1.0-sqlite](https://huggingface.co/datasets/birdsql/bird-critic-1.0-sqlite) | 修复大库上按 `(player_api_id, date)` 批量更新 `Player_Attributes` 的 SQL 问题。4 KiB B-tree 随机点查 + 原地局部 `UPDATE`  • WAL。 | NeurIPS SWE-SQL 基准；单文件 `european_football_2_template.sqlite` 约 570.1 MiB（直接改 18 万+ 行真实大表，免后台服务）。 |

## 2、汇总统计

| 宏观大类                           | 任务数 | 包含任务                                                     | 语言与生态                         | 核心 I/O 与演化特征                                          | 对应验证的 IDAX 机制                                         |
| ---------------------------------- | ------ | ------------------------------------------------------------ | ---------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| **类 1：读主导·密集小文件**        | 3      | `prettier__prettier-6604`、`pydata__xarray-6992`、`sphinx-doc__sphinx-7590` | Node.js、Python                    | 预置依赖树、海量小文件重复读、目录遍历、写占比极低           | 基础层物理页共享、按需 Radix 索引、短期 read / 紧凑 mmap 窗口 |
| **类 2：运行期构建与依赖演化**     | 3      | `build-cython-ext`、`mozilla__pdf.js-20957`、`apache__logging-log4j2` | C/Cython/Python、Node.js、Java/JVM | 运行期装依赖或反复编译生成 `.o`/`.so`/`.class`/`node_modules`、密集文件增删 | 增量封层（对比静态 DAX）、页交接（Handoff）、NativeBlockGC   |
| **类 3：大数据批处理与大文件映射** | 4      | `reshard-c4-data`、`hf-model-inference`、`large-scale-text-editing`、`count-dataset-tokens` | Python、PyTorch、Shell/Vim         | 数百 MiB 级批量读写、万人级文件周转、大权重文件只读 mmap     | 大工作集缓存共享上限、紧凑 mmap 窗口与 KVM EPT 预映射        |
| **类 4：随机访问与原地局部更新**   | 2      | `dbt-incremental-late-arriving-sales`、`SQLite_494`          | DuckDB/dbt、SQLite（免后台服务）   | ~500 MiB 单文件大库随机页/块读、原地局部覆写、WAL 追加       | 4 KiB 页/块级 CoW（对比 OverlayFS 整文件 copy-up）、选择性 Compaction |
| **合计**                           | **12** | **4 大类全覆盖（主实验可从中精选 6–8 项）**                  | **跨 6 种主流生态**                | **覆盖小文件读、大块读写、mmap、文件增删、原地局部更新与运行期演化** | **全栈机制闭环验证**                                         |

### 3、初步试跑&筛选

[初筛试跑方案](https://app.notion.com/p/43289c51fab3817c8e07f3a3e5adf880?pvs=21)

**实测口径**：物理机直跑 Firecracker（4 路并发：1 父执行前导步骤 → 分叉出 3 子 → 4 VM 并发跑完后续步骤），**全部 9 项均通过** `O_DIRECT`、结果等价与零残留检查（`SQLite_494` 为 2 轮交替均值，其余 1 轮；百分比与差值均为 IDAX 相对 OverlayBD，**负值表示更省/更快**）。
 **字段速览**：*结束时文件缓存*＝4 VM 全部跑完时去重后的文件缓存总量；*文件缓存降幅(结束/全程峰值/分叉后)*＝三个时间点（全部跑完 / 全程最高值 / 刚分叉完成）的文件缓存变化；*全程内存×时长积分*＝把每 50 ms 的实时内存占用按时间累加（单位 GiB·s，越低代表全程占内存越少）。

| **大类** | **任务 ID** | **单 VM 配额** | **总物理内存 (PFN)
 OBD→IDAX (MiB)** | **总物理内存变化
 (ΔMiB)** | **结束时文件缓存
 OBD→IDAX (MiB)** | **文件缓存变化
 (结束 / 峰值 / 分叉后)** | **容器峰值内存
 OBD→IDAX (MiB)** | **全程内存×时长积分
 OBD→IDAX (GiB·s)** | **分叉耗时 (ms) /
 命令累计耗时 (s)** | **是否适合与原因** |
 | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
 | **类 2**
 运行期构建与依赖演化 | `mozilla__pdf.js-20957` | 2048 MiB | 5383.0 → 4597.3 | **-14.6%**
 (-785.7) | 1304.8 → 611.4 | **-53.1%** / -53.1% / -62.2% | 8429.4 → 7190.0
 (-14.7%) | 1254.5 → 1088.7
 (-13.2%) | 1053 → 1588
 704.9 → 707.5 (+0.4%) | **适合**：装完海量 Node 依赖后多分支共用，总内存省 14.6%（786 MiB）、文件缓存省一半多，运行速度基本不变。 |
 |  | `apache__logging-log4j2` | 3072 MiB | 6597.6 → 6333.4 | **-4.0%**
 (-264.2) | 2025.0 → 1219.2 | **-39.8%** / -34.9% / -50.2% | 10324.4 → 9666.0
 (-6.4%) | 1530.4 → 1315.7
 (-14.0%) | 1456 → 1299
 672.9 → 673.0 (+0.0%) | **可选**：文件缓存省近四成、内存积分降 14%，但 Java 进程自身占内存太大，总内存只省 4.0%；想补齐 Java 生态时可带。 |
 |  | `build-cython-ext` | 2048 MiB | 2979.8 → 2825.0 | **-5.2%**
 (-154.8) | 680.7 → 280.5 | **-58.8%** / -32.6% / -66.7% | 3677.0 → 3658.5
 (-0.5%) | 252.2 → 248.6
 (-1.4%) | 1014 → 1400
 203.7 → 205.2 (+0.7%) | **不适合**：总内存只省 5.2%（155 MiB），收益偏小，而且还是 Python 项目，和已有任务重复。 |
 | **类 3**
 大数据批处理与大文件映射 | `hf-model-inference` | 3072 MiB | 4793.2 → 2930.2 | **-38.9%**
 (-1863.0) | 2449.7 → 769.8 | **-68.6%** / -68.6% / -53.5% | 5983.2 → 3864.0
 (-35.4%) | 112.6 → 67.6
 (-40.0%) | 836 → 982
 59.3 → 59.8 (+0.9%) | **适合**：9 个里省内存最多，总内存省 38.9%（1.86 GiB）、缓存省 68.6%，4 路并发推理还快了 1.7%，很代表 AI 推理场景。 |
 |  | `count-dataset-tokens` | 2048 MiB | 3662.2 → 3135.5 | **-14.4%**
 (-526.7) | 1067.6 → 472.6 | **-55.7%** / -27.9% / -68.9% | 4578.6 → 3944.3
 (-13.8%) | 112.3 → 101.9
 (-9.2%) | 974 → 1271
 75.8 → 75.8 (+0.0%) | **适合**：总内存省 14.4%（527 MiB）、文件缓存省 55.7%，跑得快且速度零损耗，能代表数据分析与分词场景。 |
 |  | `reshard-c4-data` | 3072 MiB | 11342.7 → 9349.0 | **-17.6%**
 (-1993.7) | 1813.5 → 1759.4 | **-3.0%** / -3.0% / -51.7% | 15316.8 → 17390.1
 (+13.5%) | 978.1 → 1035.1
 (+5.8%) | 2088 → 2078
 260.3 → 280.8 (+7.9%) | **不太适合**：虽然总内存省了 1.95 GiB，但 4 个分支都在大量写新文件，缓存基本没省（-3%），峰值内存反涨 13.5% 且变慢 7.9%。 |
 |  | `large-scale-text-editing` | 2048 MiB | 5215.6 → 5225.2 | **+0.2%**
 (+9.6) | 619.7 → 616.7 | **-0.5%** / -0.5% / -52.9% | 7478.1 → 8068.5
 (+7.9%) | 661.5 → 686.8
 (+3.8%) | 1333 → 1439
 564.9 → 566.4 (+0.3%) | **不适合（反面例子）**：主要是各改各的大文本、几乎没有共享空间，内存没省，但速度只慢 0.3%，说明没收益时也不会明显拖后腿。 |
 | **类 4**
 随机访问与原地局部更新 | `SQLite_494`
 *（2 轮交替）* | 2048 MiB | 3351.2 → 3022.2 | **-9.8%**
 (-329.0) | 1482.7 → 914.9 | **-38.3%** / -21.1% / -49.2% | 4226.6 → 3805.6
 (-10.0%) | 44.3 → 36.4
 (-17.9%) | 1169 → 1324
 8.5 → 9.6 (+13.0%) | **适合**：570 MiB 单库里只改局部数据，没改的部分 **100%** 跨分支共享（原方案为 0%），总内存省 329 MiB、缓存省 38.3%，补齐数据库场景。 |
 |  | `dbt-incremental-late-arriving-sales` | 3072 MiB | 3937.3 → 3844.8 | **-2.4%**
 (-92.5) | 830.3 → 805.2 | **-3.0%** / -3.0% / -47.2% | 5546.7 → 5280.2
 (-4.8%) | 419.4 → 394.4
 (-6.0%) | 898 → 928
 339.4 → 336.3 (-0.9%) | **不适合**：DuckDB 落盘时同时改文件头和文件尾，当前系统只记首尾一个大区间，把中间没改的数据也算成改过导致共享失效（仅 2.1%），总内存只省 2.4%。 |

**核心结论**

- 适合作为实验 workload（4 项核心 + 1 项可选，覆盖不同场景）

  ：

  - `hf-model-inference`：AI 模型加载推理，省内存最明显（总内存 **-38.9% / 1.86 GiB**、文件缓存 **-68.6%**，并发推理还快 1.7%）。
  - `mozilla__pdf.js-20957`：前端 Node 大量依赖安装与测试，总内存 **-14.6%（786 MiB）**、文件缓存 **-53.1%**，速度基本不变。
  - `count-dataset-tokens`：数据处理与分词统计，总内存 **-14.4%（527 MiB）**、文件缓存 **-55.7%**，跑得快且速度无损耗。
  - `SQLite_494`：单文件数据库随机读写与局部修改，总内存 **-9.8%（329 MiB）**、文件缓存 **-38.3%**，未改部分 **100%** 跨分支共享，填补数据库类空白。
  - `apache__logging-log4j2`（可选）：Java/Maven 多模块编译，文件缓存省 **39.8%**、内存积分降 **14%**，只是 Java 进程自身占内存大导致总内存只省 4.0%；为了生态更丰富可以带上。
  - 配合原有的 3 个类 1 代码修复任务（`xarray`、`sphinx`、`prettier`），一共 **7–8 个任务**，覆盖代码修复、前端依赖、AI 推理、数据处理、数据库（及可选 Java 编译），类型足够丰富且互不重复。

- 不适合作为主实验 workload（4 项）

  ：

  - `build-cython-ext`：总内存只省 5.2%（155 MiB），收益偏小，且同样是 Python 项目，与类 1 重复。
  - `reshard-c4-data`：虽然总内存省了 1.95 GiB，但 4 个分支都在疯狂写新文件，文件缓存基本没省（-3.0%），峰值内存反涨 **13.5%** 且变慢 **7.9%**。
  - `large-scale-text-editing`：纯私有大文本编辑，几乎没有可共享数据，内存没省；但运行只慢 0.3%，适合当“没有共享空间时也不会明显拖慢程序”的反面例子。
  - `dbt-incremental-late-arriving-sales`：总内存只省 2.4%，原因是 DuckDB 落盘会同时改文件头和文件尾，当前系统只按“从头到尾一整段”记改动，误把中间没改的数据也算成改过（共享率跌到 2.1%），适合留作后续改进系统的案例。