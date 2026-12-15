# IncrementalDAX 评估工作负载选型

> 这份调研记录反映选型时的任务范围。当前输入与验证器以[任务库](../../evaluation/workloads/README.md)为准。四路评测只覆盖 Xarray、HF 推理和 C4 重分片，见[实测结果](results/FAIR-RESULTS.md)。

**当时建议主实验选 8 项，其中 2 项专门检验 IDAX 的局限。** 用 Xarray 和 Prettier 测预装依赖，用 PDF.js、HF 推理和分词统计测运行期生成的文件，用 SQLite 测大文件局部更新。把 C4 重分片和百万行 CSV 编辑放进同一张主结果表，分别检验大量私有输出和整文件重写的代价。

截至 2026-12-12，[初始调研](archive/planning/candidates.md)的 18 项中有 10 项进入[试跑记录](archive/planning/pilot.md)，另增 SQLite 和 dbt 两项。合并去重后共 **20 项**。其中 **12 项**进入本轮筛选（3 项有历史实验，9 项有新试跑），另 8 项保留作专项候选。本文更新[评估指南](archive/planning/evaluation-guide.md)中 §E.1 的任务建议。

## 1. 主实验怎么选

沿用试跑清单的四类划分，主实验包含预装文件密集读取 2 项、运行期构建 1 项、数据处理与大文件访问 4 项、数据库局部更新 1 项。数据类占四席，因为加载权重、扫描后输出单值、重建目录树、整文件写回对共享的影响不同。

选型先看文件何时产生、分叉后哪些页会被多次读取、各分支会改写多少数据，再看能否冻结真实轨迹并验证结果。下表的分叉点是采样目标，实际切点以工具记录、落盘证据和后续访问为准。

| 类别 | 任务与来源 | 主要文件访问 | 建议的回放方式与验收 |
| --- | --- | --- | --- |
| 1 · 预装依赖 | [`pydata__xarray-6992`](https://github.com/pydata/xarray/pull/6992) · SWE-bench Verified | 修复索引行为。pytest 反复加载 NumPy、Pandas 和共享库，分支只改少量源码 | 从基础镜像独立启动，另在复现问题后分叉。核对每条路径的补丁、退出码和 pytest 结果 |
| 1 · 密集小文件 | [`prettier__prettier-6604`](https://github.com/prettier/prettier/pull/6604) · SWE-PolyBench | 修复 TypeScript 括号格式。Jest 遍历预装的 `node_modules`，V8 另有私有堆 | 独立采样后按真实公共前缀回放。核对补丁和 Jest 结果，分开看文件页与匿名内存 |
| 2 · 运行期构建 | [`mozilla__pdf.js-20957`](https://github.com/SWE-bench-Live/RepoLaunch-trajectory-archive/tree/main/linux_tasks/js/playground/mozilla__pdf.js-20957) · RepoLaunch | `npm ci` 新建依赖树，随后转译并执行 `gulp unittestcli` | 依赖安装完成后分叉。限定在构建与 CLI 测试阶段，核对 1,127 specs、0 failures、56 pending 的原始基线 |
| 3 · 大文件加载 | [`hf-model-inference`](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/hf-model-inference) · Terminal-Bench 2.1 | 运行期写入约 255 MiB 的 DistilBERT 权重，随后 CPU 加载并启动 Flask 服务 | 权重完整落盘、服务启动前分叉。核对权重哈希及正负样例、错误输入的 API 响应，实测 `mmap` 和驻留页 |
| 3 · 数据扫描 | [`count-dataset-tokens`](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/count-dataset-tokens) · Terminal-Bench 2.1 | 获取 OpenThoughts 样本和 Qwen2.5 分词器，扫描 science 子集，只写一个整数 | 先独立回放，有共同准备阶段再测分叉。固定数据与分词器版本，复算并核对 `/app/answer.txt` |
| 4 · 局部更新 | [`SQLite_494`](https://huggingface.co/datasets/birdsql/bird-critic-1.0-sqlite) · BIRD-CRITIC-1.0-SQLite | 在约 570.1 MiB 单库中按球员和日期更新 `Player_Attributes`，同一文件内同时有改动页和未改页 | 在一致的数据库状态上、写事务开始前分叉。核对目标行、未改行、完整性和跨分支隔离，记录实际页大小和日志模式 |
| 3 · **批量私有写** | [`reshard-c4-data`](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/reshard-c4-data) · Terminal-Bench 2.1 | 共享约 780 MiB、9,898 个文件的输入。各分支遍历目录、写分片、解压恢复 | 在批量输出前分叉。核对每目录至多 30 项、单文件至多 15 MiB、恢复后的目录结构与内容哈希 |
| 3 · **整文件重写** | [`large-scale-text-editing`](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/large-scale-text-editing) · Terminal-Bench 2.1 | Vim 宏处理百万行 CSV。试跑中每个分支复制、整文件读入再顺序写回 | 在创建私有副本或首次整文件编辑前分叉。校验宏约束、Vim 退出码，并将结果与 `expected.csv` 逐字节比较 |

### 为什么保留 C4 和 CSV

- **C4 揭示不同内存指标会给出相反结论。** 试跑总物理页占用下降 17.6%，但连续峰值增加 13.5%，内存时间积分增加 5.8%，命令累计耗时增加 7.9%。只报总物理页会漏掉并发写入期间的代价。
- **CSV 检验共享能维持多久。** 刚分叉时文件缓存少 52.9%，到结束只少 0.5%，总物理页占用增加 0.2%。与 SQLite 并列，可以观察整文件写回和局部更新下未改页的保留程度。原调研把它列为 P0，大文件局部写的验证应交给 SQLite。

**Prettier 与 PDF.js** 都用 Node.js，前者读取镜像内的依赖，后者在运行期安装依赖。**HF 与分词统计** 都要准备模型相关文件，前者要加载大权重并维持服务，后者扫描后只输出一个数。跨任务对照用于解释现象，增量封层的净贡献要在同一任务上用 Static-DAX 消融验证。

若预算只够 **7 项**，保留 C4，将 CSV 移至附录。若只够 **6 项**，再将分词统计移至附录，仍覆盖四类访问模式。若更重视 Java 工具链，可在采样前用 Log4j2 替换分词统计。正式实验开始后，按预先确定的清单报告全部结果，包括退化项。

## 2. 选型依据

### 2.1 物理机 Firecracker 初筛，9 项

数据来自[新试跑记录第 3 节](archive/planning/pilot.md)。父 VM 执行前导步骤，派生 3 个子 VM，父子共 4 个 VM 并发完成后续步骤。原记录报告 9 项均通过 `O_DIRECT`、两侧结果等价及零残留检查。SQLite 取两轮交替均值，其余各一轮。结果只用于筛选，尚不足以判断小幅差异是否稳定。

下表均按 **OverlayBD → IDAX** 排列。变化率为 `(IDAX / OverlayBD − 1) × 100%`，负值表示占用更低或耗时更短，沿用原始记录的舍入值。PFN 按宿主物理页帧号去重。文件缓存变化按时间点标明，避免将刚分叉的收益当作结束时的收益。

| 任务 | 每 VM 配额 (MiB) | 总物理 PFN (MiB) | ΔPFN (MiB) | ΔPFN | 结束文件缓存 (MiB) | 缓存变化，分叉后 / 峰值 / 结束 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| PDF.js | 2048 | 5383.0 → 4597.3 | -785.7 | -14.6% | 1304.8 → 611.4 | -62.2% / -53.1% / -53.1% |
| Log4j2 | 3072 | 6597.6 → 6333.4 | -264.2 | -4.0% | 2025.0 → 1219.2 | -50.2% / -34.9% / -39.8% |
| Cython | 2048 | 2979.8 → 2825.0 | -154.8 | -5.2% | 680.7 → 280.5 | -66.7% / -32.6% / -58.8% |
| HF 推理 | 3072 | 4793.2 → 2930.2 | -1863.0 | -38.9% | 2449.7 → 769.8 | -53.5% / -68.6% / -68.6% |
| 分词统计 | 2048 | 3662.2 → 3135.5 | -526.7 | -14.4% | 1067.6 → 472.6 | -68.9% / -27.9% / -55.7% |
| C4 重分片 | 3072 | 11342.7 → 9349.0 | -1993.7 | -17.6% | 1813.5 → 1759.4 | -51.7% / -3.0% / -3.0% |
| CSV 编辑 | 2048 | 5215.6 → 5225.2 | +9.6 | +0.2% | 619.7 → 616.7 | -52.9% / -0.5% / -0.5% |
| SQLite | 2048 | 3351.2 → 3022.2 | -329.0 | -9.8% | 1482.7 → 914.9 | -49.2% / -21.1% / -38.3% |
| dbt / DuckDB | 3072 | 3937.3 → 3844.8 | -92.5 | -2.4% | 830.3 → 805.2 | -47.2% / -3.0% / -3.0% |

按[项目的计量方式](../../IDAX_sandbox/results/paper-eval/README.md)，连续峰值取 cgroup 的 `memory.peak`，内存时间积分每 50 ms 采样一次 `memory.current`。两者与阶段性去重 PFN 的采集范围和时间粒度不同。命令累计耗时为各命令墙钟之和，并发命令的时间会重叠，应与整组端到端历时、分叉就绪时间分别报告。

| 任务 | 连续峰值 (MiB) | 内存时间积分 (GiB·s) | 分叉 (ms) | 命令累计 (s) |
| --- | ---: | ---: | ---: | ---: |
| PDF.js | 8429.4 → 7190.0 (-14.7%) | 1254.5 → 1088.7 (-13.2%) | 1053 → 1588 | 704.9 → 707.5 (+0.4%) |
| Log4j2 | 10324.4 → 9666.0 (-6.4%) | 1530.4 → 1315.7 (-14.0%) | 1456 → 1299 | 672.9 → 673.0 (+0.0%) |
| Cython | 3677.0 → 3658.5 (-0.5%) | 252.2 → 248.6 (-1.4%) | 1014 → 1400 | 203.7 → 205.2 (+0.7%) |
| HF 推理 | 5983.2 → 3864.0 (-35.4%) | 112.6 → 67.6 (-40.0%) | 836 → 982 | 59.3 → 59.8 (+0.9%) |
| 分词统计 | 4578.6 → 3944.3 (-13.8%) | 112.3 → 101.9 (-9.2%) | 974 → 1271 | 75.8 → 75.8 (+0.0%) |
| C4 重分片 | 15316.8 → 17390.1 (+13.5%) | 978.1 → 1035.1 (+5.8%) | 2088 → 2078 | 260.3 → 280.8 (+7.9%) |
| CSV 编辑 | 7478.1 → 8068.5 (+7.9%) | 661.5 → 686.8 (+3.8%) | 1333 → 1439 | 564.9 → 566.4 (+0.3%) |
| SQLite | 4226.6 → 3805.6 (-10.0%) | 44.3 → 36.4 (-17.9%) | 1169 → 1324 | 8.5 → 9.6 (+13.0%) |
| dbt / DuckDB | 5546.7 → 5280.2 (-4.8%) | 419.4 → 394.4 (-6.0%) | 898 → 928 | 339.4 → 336.3 (-0.9%) |

- HF 的 PFN **相对降幅**最大，减少 1,863.0 MiB（约 1.82 GiB）。C4 的**绝对降幅**最大，减少 1,993.7 MiB。原记录提到 HF 并发推理子阶段快 1.7%，全程命令累计耗时则增加 0.9%。
- PDF.js 命令累计只增加 0.4%，分叉却多用 535 ms。SQLite 的命令累计增加 1.1 s（+13.0%），同时节省 329.0 MiB。两项都需要单列延迟，短任务尤其容易受固定开销影响。
- 原记录中 SQLite 的未改部分共享率为 100%（OverlayBD 为 0%），dbt 的共享率为 2.1%。这些比例仅描述原探测范围。复测时公布采样页数、分母和文件偏移到宿主 PFN 的对应关系，不能推算为整库或整机节省比例。

### 2.2 历史 SWE 实验，3 项

以下取自 [IDAX_sandbox 的 E1 报告](../../IDAX_sandbox/results/paper-eval/paper_eval_report.md)。该实验在专用 L1 内运行 Firecracker，7 条分支、最多 4 个 VM 并发，每侧 3 轮。列出两侧中位数的相对变化，PFN 和文件缓存均取阶段采样最大值。平台、分叉方式和统计量与上表不同，两批数据分开报告。

| 任务 | 总物理 PFN | 文件缓存 PFN | 连续峰值 | 内存时间积分 | 命令累计 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Xarray | -35.8% | -67.9% | -32.0% | -32.2% | -0.7% |
| Prettier | -15.6% | -46.5% | -12.1% | -15.2% | -0.7% |
| Sphinx | -29.3% | -54.0% | -24.9% | -22.4% | +0.6% |

三项保留原 7 分支回归。主表选 Xarray 和 Prettier，以覆盖科学计算依赖和 Node.js 小文件树。两项均需用本轮平台、策略和采样器重新测量。

## 3. 其余候选的用途

### 3.1 本轮另外 4 项

| 类别 | 任务与来源 | 适合回答的问题 | 建议安排 |
| --- | --- | --- | --- |
| 1 | [`sphinx-doc__sphinx-7590`](https://github.com/sphinx-doc/sphinx/pull/7590) · SWE-bench | C++ 域解析器修复会反复读取 Python 小源码文件。与依赖较重的 Xarray 相比，工作集变小时收益如何变化？ | 保留历史回归。已有 10 条公开、7 条历史轨迹，适合复查小文件路径 |
| 2 | [`apache__logging-log4j2`](https://huggingface.co/datasets/JetBrains-Research/EnvBench-trajectories/blob/4ffd02bed0f39fd87bffe3be7edf2440aba16cd1/jvm/bash_agent-4o/trajectories/apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415.jsonl) · EnvBench JVM | 安装 Java 17 后，JDK、JAR 的共享能抵消多少 JVM 私有堆和各自 `target` 的开销？结束文件缓存少 39.8%，总 PFN 只少 4.0% | 优先补充 Java 生态。公开轨迹 4 条，固定仓库提交 `204d8251…`。原轨迹用 `-DskipTests` 编译，测试结果应另验 |
| 2 | [`build-cython-ext`](https://github.com/harbor-framework/terminal-bench-2-1/tree/main/tasks/build-cython-ext) · Terminal-Bench 2.1 | 反复修改、编译、导入 Pyknotid 扩展时，短命的 `.o`、`.so` 能否复用？结束文件缓存少 58.8%，连续峰值只少 0.5% | 公开轨迹 16 条。适合多轮编译与回收专项。若 PDF.js 无法形成可验收分支，可补构建类，但会失去 Node.js 预装与新装的配对 |
| 4 | [`dbt-incremental-late-arriving-sales`](https://github.com/Snowflake-Labs/data-eng-bench/tree/main/tasks/dbt-incremental-late-arriving-sales) · data-eng-bench | 在约 489 MB 的 `retail.duckdb` 上多轮增量构建，离散写入如何影响未改块共享？ | 尚未注册。优先用于脏区间跟踪的诊断和改进前后对照，核对迟到销售记录与 SCD2 历史版本 |

**dbt 值得保留为实现诊断。** 当前 [`idax_catalog_dirty()`](../../idaxfs/linux/idax/native_catalog.inc#L199-L241) 对同一 inode 的多次写入取最小起点和最大终点。若同一轮同时改文件头和尾，中间未写区域也会落在这个区间内。复测建议对照实际写偏移、记录的脏区间和未改页 PFN，验证这一机制能解释多少共享损失。它与 CSV 确实写回整个文件的情形有区别。

### 3.2 初始调研保留的 8 项

这 8 项已进入[统一注册表](../../evaluation/workloads/tasks/)，未列入本轮 9 项试跑。旧调研的镜像容量、单次 Guest Cached、下载字节数和轨迹步数仅供准备资源，不能据此估算跨 VM 可共享的驻留页。

| 任务 | 来源 | 公开轨迹 | 保留价值与启用条件 |
| --- | --- | ---: | --- |
| [`train-fasttext`](../../evaluation/workloads/tasks/train-fasttext/manifest.json) | Terminal-Bench 2.1 | 16 | Yelp Parquet 预处理、训练和模型写出。需要训练类对照时启用，先锁定数据、依赖、随机种子和精度验收 |
| [`write-compressor`](../../evaluation/workloads/tasks/write-compressor/manifest.json) | Terminal-Bench 2.1 | 16 | 小输入与编译工具链。适合分离编译器加载和数据 I/O，核对压缩大小与解压内容 |
| [`caffe-cifar-10`](../../evaluation/workloads/tasks/caffe-cifar-10/manifest.json) | Terminal-Bench 2.1 | 16 | C++ 构建后训练 500 次迭代。适合多代快照与回收，先证明训练检查点可恢复 |
| [`build-pov-ray`](../../evaluation/workloads/tasks/build-pov-ray/manifest.json) | Terminal-Bench 2.1 | 16 | 源码编译、安装和渲染。需要构建后读取新二进制的场景时启用，固定源码与渲染验收 |
| [`compile-compcert`](../../evaluation/workloads/tasks/compile-compcert/manifest.json) | Terminal-Bench 2.1 | 16 | OCaml / Coq 编译器构建。适合重型工具链压力测试，按现有配置单 VM 需规划 32 GiB |
| [`duckdb__duckdb-23413`](../../evaluation/workloads/tasks/duckdb__duckdb-23413/manifest.json) | RepoLaunch | 1 | C++ 双路构建 DuckDB 本身，与上面的 dbt 数据库更新分开。保留原测试 4,518 通过、1 失败的基线 |
| [`django__django-16819`](../../evaluation/workloads/tasks/django__django-16819/manifest.json) | SWE-bench Verified | 11 | ORM 迁移优化。需要大型 Python 源码树或同仓库跨版本对照时启用 |
| [`matplotlib__matplotlib-24177`](../../evaluation/workloads/tasks/matplotlib__matplotlib-24177/manifest.json) | SWE-bench Verified | 11 | 图形计算和绘图测试。需要科学计算扩展时启用，先固定字体、后端和图像比较规则 |

## 4. 从候选清单到可回放的实验

### 4.1 当前能直接用什么

[统一工作负载库](../../evaluation/workloads/README.md)离线严格校验通过，包括原始轨迹核对。原 18 项任务共 **199 条去重公开轨迹**（`public_multi`）和 **21 条历史轨迹**（`legacy_exp3`）。截至本次核对，正式任务目录中尚无 `live_llm` 采样批次，也没有已验证的 `grpo_setup.json`。升级后的采样器支持在线采样，已登记的轨迹数不能视为已验收的同策略分支数。

| 主实验任务 | 公开 / 历史 | 公开动作前缀复用率 | 正式采样前要补齐的内容 |
| --- | ---: | ---: | --- |
| [Xarray](../../evaluation/workloads/tasks/pydata__xarray-6992/manifest.json) | 11 / 7 | 0.00% | 固定原问题、仓库提交和 pytest 验证器。`/testbed` 在基础镜像已存在，不能凭目录非空判定有新增热点 |
| [Prettier](../../evaluation/workloads/tasks/prettier__prettier-6604/manifest.json) | 0 / 7 | — | 从原问题补采同策略轨迹。历史 7 条仅作回归，不复制成 8 条 |
| [PDF.js](../../evaluation/workloads/tasks/mozilla__pdf.js-20957/manifest.json) | 1 / 0 | — | 唯一公开记录为 5 条构建命令。固定环境搭建任务说明、离线 npm 源及实际依赖路径，补采安装完成后的真实续跑 |
| [HF 推理](../../evaluation/workloads/tasks/hf-model-inference/manifest.json) | 11 / 0 | 0.00% | 锁定模型版本、依赖包和权重校验值，核对实际写入目录。服务在各分支内启动和验证 |
| [分词统计](../../evaluation/workloads/tasks/count-dataset-tokens/manifest.json) | 16 / 0 | 3.11% | 固定样本、筛选条件和分词器。任务引用 1k 样本集，[历史适配记录](../../evaluation/AgentSandboxBench/docs/EXTERNAL_WORKLOADS_SUMMARY.md)列出 26 行输入，复测需记录实际读入行数和哈希 |
| [SQLite](../../evaluation/workloads/tasks/SQLite_494/manifest.json) | 0 / 0 | — | 原始模板实测页大小 1024 字节、日志模式 `WAL`。保留初态，复核更新的两行及其余行 |
| [C4 重分片](../../evaluation/workloads/tasks/reshard-c4-data/manifest.json) | 11 / 0 | 1.65% | 固定输入树和分片约束，先验收恢复结果。注册表中上游标记为 0 通过、9 失败、2 未报告，逐条核实实际执行到的阶段 |
| [CSV 编辑](../../evaluation/workloads/tasks/large-scale-text-editing/manifest.json) | 16 / 0 | 1.54% | 固定输入和期望文件，记录真实编辑与写回方式。旧调研约 34 步和新记录 50 步都只代表单条轨迹 |

动作前缀复用率反映工具调用序列的相同程度，文件页共享率反映不同 VM 实际访问的物理页。两者可以相差很大，例如 HF 的公开轨迹没有相同动作前缀，在显式分叉试跑中仍观察到文件缓存下降。少于两条公开轨迹时，上表不计算复用率。

### 4.2 采样和复验

以[任务清单与就绪检查](../../evaluation/workloads/README.md)为准。19 项已登记任务中，题面、镜像、离线资产或验收器不足的任务需先补齐缺项。SQLite 采用 BIRD 原始模板，dbt 仍列作诊断候选。HF 按官方 `/app/model_cache/sentiment_model` 路径检查，需区分历史测试的 `/opt/asb-work/model`。

1. 在 A 上先用无模型夹具验证原生快照。获得 API 凭据后优先试采 HF、C4，再补 Xarray。每组记录实际完成数、独立路径数和并发峰值。
2. 将独立组、准备后续采、主干分支和按得分裁剪的树分别登记。在完整轮末保留快照，记录准备完成与后续实际访问的证据。
3. 冻结后将[同一批事件](../../evaluation/rollout/README.md)交给 A 和 C。先 A 后 C，再 C 后 A。每次用全新的根 VM，执行每条命令并核对终验。第一轮 A 同时承担复验，无需另跑一次。系统性能按整组记账，保留失败、超时和负收益结果。
