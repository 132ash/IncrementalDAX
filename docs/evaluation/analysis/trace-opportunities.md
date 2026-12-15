# 线性轨迹中的产物生成、使用与分叉时机

在 17 项任务的 199 条公开轨迹中，**62 条**出现显式生成文件或目录、后续另一步再使用的命令组合。其中 44 条只匹配到脚本。去掉已识别的脚本，剩 **18 条，分布在 7 项任务**。其中 9 条至少有一对生成、使用步骤的预期退出码均为 0。下文把这样的命令组合称为“配对”。

这组数据可用于筛选有复用机会的分叉点。线性轨迹只能显示一个后续使用者在什么时候可能读某个路径，无法证明两个分支会读同一批页。未测量文件大小、物理页重叠、封层开销和净收益。**不能把 18/199 解释为增量封层的适用率或受益率。**

[逐条 CSV](trace-opportunities.csv) · [检测脚本](../../../evaluation/workloads/tools/trace_opportunities.py) · [测试](../../../evaluation/workloads/tools/tests/test_trace_opportunities.py) · [冻结图的分叉时机](fork-behavior.md) · [四路回放实测](../results/FAIR-RESULTS.md#切点与后继访问)

## 同一批轨迹换一个分叉位置

在一条有 `N` 步的轨迹上，假设完成第 `k` 步后分叉。对于一条生成步 `i`、使用步 `j` 的配对，只有 `i ≤ k < j` 才计入该位置。每条轨迹在每列最多贡献一次。分母统一为至少 3 步的 182 条公开轨迹，保证两个位置之后都还有步骤。

| 配对范围 | 第 2 步后 | 完成 ⌊N/2⌋ 步后 | 两处都命中 | 仅第 2 步后 | 仅半程 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 含脚本 | 15/182 | 30/182 | 9 | 6 | 21 |
| 剔除识别出的脚本 | 1/182 | 4/182 | 1 | 0 | 3 |

半程多捕获 21 条含脚本的配对，也漏掉了 6 条早期配对。若把长度恰为 2 步的 11 条也纳入半程统计，结果为 30/193 和 4/193。另 6 条仅有一步。半程按**工具步骤数**计算，每条命令可以包含多个操作，步骤位置和实际执行时长、令牌数无固定关系。两个假设位置均未使用实测结果或任务完成情况来筛选。

## 现有轨迹的动作分歧落在哪里

**公开组中 62 条有可比较的公共前缀，其中 45 条最长只共享第一步。** 这批 62 条与前文检测到生成、使用配对的 62 条只重叠 23 条。重叠部分有 8 条含非脚本配对。按前文的消费规则，没有一条配对跨过实际观察到的动作分歧。把复制命令的源文件也算作读取后，出现一对轨迹，两条路径都复制了同一个五行样本。

在同一任务、同一来源内两两对齐，从第 1 步开始比较。要求有 `k ≥ 1` 个连续相同的动作，且两条轨迹的第 `k+1` 步都能还原、动作不同。若先遇到路径结束、不可还原的步骤或统一提交标记，就放弃该对。每条轨迹可有多处分歧，统计跨分歧配对时检查所有满足条件的 `k`，每列每条轨迹至多计一次。

| 来源 | 全部轨迹 | 有分歧伙伴 | 最长前缀至少两步 | 前缀内有生成 | 本路径有配对跨分歧 | 双方使用相同产物 | 双方使用相同产物，含复制源 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 公开 | 199 | 62 | 17 | 6 | 0 | 0 | 2 |
| 历史 Exp3 | 21 | 21 | 21 | 7 | 0 | 0 | 0 |

公开组有分歧伙伴的轨迹分布在 13 项任务。最长前缀长度为 1、2、3、4、5、7、8 步的轨迹分别有 45、6、3、2、2、2、2 条。历史组长度为 13、15、24、28、29、30 步的分别有 6、3、1、3、5、3 条。无可用伙伴的 137 条公开轨迹包括只有一条记录的 PDF.js 和 DuckDB。

**单独检查复制源。** [CSV 路径一](../../../evaluation/workloads/tasks/large-scale-text-editing/trajectories/normalized/public-54b9eda76d8ad171.jsonl)与[路径二](../../../evaluation/workloads/tasks/large-scale-text-editing/trajectories/normalized/public-b8a57aeee90dc9f1.jsonl)前 5 步相同。第 5 步通过 `head -5` 生成 `/app/test_small.csv`，第 6 步写入不同的 Vim 宏，之后分别在第 7 和第 11 步复制该样本，两次预期退出码均为 0。原规则只记录 `cp` 的目标路径。在最后一列，额外将简单 `cp SRC DST` 的源路径计作消费，其他规则不变。该样本很小，无法说明共享能节省多少内存。目录级操作也可能漏检。例如同一次 `git clone` 后多次编译同一项目，检测器没有展开整个源码目录。

**比较口径。** 使用 [`common.action_key`](../../../evaluation/workloads/tools/common.py) 比较规范化动作。允许有内容的 shell 命令、终端按键、带路径的文件读取和带路径与内容摘要的文件写入。其他工具、空指令、含 `COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` 的指令均中断比较。命令只裁剪首尾空白，同时保留工作目录和执行方式，忽略观测反馈。动作相同无法保证输入状态、命令输出、退出码或磁盘内容相同。公开组的 95 个无序分歧对中有 70 对记录的模型名不同。历史组来自预设公共前缀的续跑。两组均无法据此估计同一策略在线采样会产生多长的可复用前缀。

CSV 中 `max_prefix` 为最长合格前缀，0 表示未找到合格伙伴。`prefix_peers` 逐一列出 `k:伙伴ID`。`prefix_producer` 检查前缀内是否出现生成指令。`prefix_pair`、`prefix_non_script` 检查本路径有无配对跨过任一分歧。`prefix_both` 要求双方从同一生成步、同一类型和路径出发，在各自的后续步骤中都找到消费。`prefix_both_with_cp` 加入复制源。`prefix_evidence` 保留分歧位置、伙伴、匹配口径、本路径生成步及首个后续使用步、类型和路径。`model_name` 来自任务来源清单。

## 按任务与来源复核

“生成”统计至少有一个候选生成步骤的轨迹。“双零”要求至少一对的两端均记录预期退出码 0。“重复”要求同一次生成后有至少两个不同的使用步骤。后两列“非脚本”只剔除检测器识别出的脚本，仍可能包含小文件。任务无该来源时在 CSV 中留空，未计入分母。

| 公开任务 | 轨迹 | 生成 | 配对 | 双零 | 重复 | 非脚本配对 | 非脚本双零 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| apache__logging-log4j2 | 4 | 0 | 0 | 0 | 0 | 0 | 0 |
| build-cython-ext | 16 | 7 | 6 | 5 | 5 | 0 | 0 |
| build-pov-ray | 16 | 14 | 6 | 2 | 4 | 6 | 2 |
| caffe-cifar-10 | 16 | 15 | 0 | 0 | 0 | 0 | 0 |
| compile-compcert | 16 | 13 | 1 | 1 | 1 | 1 | 1 |
| count-dataset-tokens | 16 | 13 | 6 | 5 | 1 | 1 | 1 |
| django__django-16819 | 11 | 7 | 5 | 1 | 3 | 0 | 0 |
| duckdb__duckdb-23413 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| hf-model-inference | 11 | 10 | 3 | 2 | 1 | 0 | 0 |
| large-scale-text-editing | 16 | 14 | 12 | 8 | 4 | 0 | 0 |
| matplotlib__matplotlib-24177 | 11 | 5 | 2 | 0 | 2 | 0 | 0 |
| mozilla__pdf.js-20957 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| pydata__xarray-6992 | 11 | 5 | 2 | 1 | 2 | 0 | 0 |
| reshard-c4-data | 11 | 6 | 3 | 1 | 2 | 0 | 0 |
| sphinx-doc__sphinx-7590 | 10 | 8 | 3 | 1 | 3 | 0 | 0 |
| train-fasttext | 16 | 13 | 10 | 9 | 5 | 7 | 3 |
| write-compressor | 16 | 8 | 1 | 0 | 0 | 1 | 0 |
| **公开合计** | **199** | **140** | **62** | **38** | **35** | **18** | **9** |

| 历史 Exp3 任务 | 轨迹 | 生成 | 配对 | 双零 | 重复 | 非脚本配对 | 非脚本双零 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| prettier__prettier-6604 | 7 | 7 | 0 | 0 | 0 | 0 | 0 |
| pydata__xarray-6992 | 7 | 0 | 0 | 0 | 0 | 0 | 0 |
| sphinx-doc__sphinx-7590 | 7 | 0 | 0 | 0 | 0 | 0 | 0 |
| **历史合计** | **21** | **7** | **0** | **0** | **0** | **0** | **0** |

19 项任务中，Prettier 仅有历史数据，SQLite_494 两种来源都没有。历史数据每项由一条主路径和六条续跑构成，前缀不独立。649 步中有 207 步含 `base64 -d` 包装，检测器不展开它们。历史组固定位置均为 0/21。该组的零命中受到命令表示方式影响，不能解读成没有运行期写入。

## 原始记录核对

- [PDF.js](../../../evaluation/workloads/tasks/mozilla__pdf.js-20957/trajectories/normalized/public-4f2d9915b1bbccfc.jsonl) 第 1 步 `npm ci` 后，第 3、5 步均为 `npx gulp unittestcli`。依赖树按工具约定推断，三个步骤预期退出码均为 0。公开数据仅一条路径，两次测试调用参数相同。
- [DuckDB](../../../evaluation/workloads/tasks/duckdb__duckdb-23413/trajectories/normalized/public-1d9f411a6acf98d7.jsonl) 第 3 步 `cmake --build build`，第 5、6、8 步调用构建目录下的 `test/unittest`。第 7 步预期退出码为 4，已排除。第 2 步后看不到这对命令，半程可见。
- [fastText](../../../evaluation/workloads/tasks/train-fasttext/trajectories/normalized/public-58c38795cca52696.jsonl) 第 17 步 `head -n 100000 data/yelp.train > data/yelp.train.small`，第 18–22 步用相同的 `-input` 训练。这些训练步骤缺少预期退出码。该候选窗口处在半程之后。另一个[训练实例](../../../evaluation/workloads/tasks/train-fasttext/trajectories/normalized/public-b0001ce92d6ab767.jsonl)第 24 步训练、第 26 步测试 `model.bin`，两端均为 0。
- [分词统计](../../../evaluation/workloads/tasks/count-dataset-tokens/trajectories/normalized/public-114fef11328bbde1.jsonl) 第 7 步下载 `metadata_train.parquet`，第 8、10、11、12 步读取同一路径。当前[离线任务清单](../../../evaluation/workloads/tasks/count-dataset-tokens/manifest.json)在执行前上传输入，需重新确认生成时机。
- [HF](../../../evaluation/workloads/tasks/hf-model-inference/trajectories/normalized/public-43ec71bdb71319c8.jsonl) 第 2、5 步写脚本，第 3、6 步分别执行下载和服务脚本。模型路径在脚本内部，检测器只匹配脚本，未匹配权重。这个漏报直接说明代理指标的局限。

## 口径与复现

从仓库根目录运行下列命令。脚本只读任务清单和已锁定的规范化轨迹，校验来源、计数及文件摘要。它不执行记录中的命令，无需 VM 或模型服务。

```bash
python3 evaluation/workloads/tools/trace_opportunities.py --check
python3 -m pytest -q evaluation/workloads/tools/tests/test_trace_opportunities.py
```

省略 `--check` 可重建 CSV。每个来源每条轨迹一行，另有 18 行缺失来源占位。按 `rollout_id` 非空筛选后得到 220 行。公开组含 8,210 个工具步骤，其中 7,781 步有 `command`，5,074 步未给预期退出码，57 条全程缺失。保留全部记录，公开组中 150 条来自 Terminal-Bench 2.1。任务规模、代理和来源分布不均，不能外推到生产流量。

1. 按原始 `step_id` 顺序计数，非命令步骤也占一个位置。解析 `write_file` 和命令首个逻辑行的 `&&` 链。忽略其他管道或分隔符后的部分。识别简单的输出重定向、复制、下载、编译、fastText 模型与训练输入、解释器调用、Vim 脚本及显式可执行路径。对直接执行的 Python 单行代码或 here-document，只在语法树中寻找带字面路径的读写调用。不执行代码，不递归解释生成的脚本。
2. 用步骤工作目录、同一行的 `cd` 与字面路径规范化路径。目录缺失时用 `?` 表示未知基准，假设同一轨迹的相对路径共用该基准。一般要求路径相等。另按工具约定将同目录 `npm ci` 与 `npx gulp` 联系起来，将 `cmake --build DIR` 与其目录内的后续路径联系起来，将 `fasttext supervised -output PREFIX` 与 `PREFIX.bin` 联系起来。按 `.py`、`.sh`、`.js`、`.vim` 或可见的脚本解释器声明标记脚本。
3. 当前步骤若有可识别的覆盖、删除、移动、链接替换、追加或 `sed -i` 编辑，先中断旧路径的配对。生成和使用须分属不同步骤，跳过预期退出码已知非零的端点，未知值保留并另报双零。管道可能掩盖前序失败，零值也无法验证实际生成或读取。
4. CSV 的 `pairs` 用 `生成步>使用步列表:类型:路径` 记录证据，不同组合由 `|` 分隔。`first_producer` 与 `producer_steps` 包含未配对的生成指令。`after_2` 和 `at_half` 用 0、1 表示是否命中，位置无效留空。`non_script_*` 只计算剔除识别出的脚本后仍存在的组合。

复杂 shell、脚本内的变量、隐式依赖缓存和文件系统别名均可能漏报。静态语法无法确定条件分支真的执行、同一路径未被改写、命令实际映射了多少页。本轮[四组回放](../results/FAIR-RESULTS.md#切点与后继访问)固定前缀、分叉点和后继命令。[逐轮切点明细](../results/fair-cuts.csv)记录根盘 I/O 与相关命令的时间窗口，仍无法确定各子路实际读取了哪些文件页。
