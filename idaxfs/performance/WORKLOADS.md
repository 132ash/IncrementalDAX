# Agent 任务轨迹与执行策略

这组实验在 **IDAX / OverlayBD** 上回放 Prettier、Sphinx、Xarray 三项代码修复任务。每个任务包含一条主干和六条分支，可以选择其中四条或全部七条。**轨迹决定执行哪些命令，策略决定公共前缀执行几次、在哪里保存状态、什么时候并发运行。**

三种策略使用同一组轨迹，因此可以分别观察执行复用、调度并发和文件页共享带来的效果。性能数值见 [RESULTS.md](RESULTS.md)，环境、指标边界及复现命令见 [TESTING.md](TESTING.md)。

## 一次任务如何运行

轨迹来自已有的模型采样：DeepSeek 在任务环境中查看工具输出，再选择下一条 shell 命令。采样先生成主干，再从两个中间状态分别生成三条延续。命令、输出、退出码和路径随后固定下来；当前实验直接回放这些工具调用，测量时间不包含模型推理。

每条工具调用可以读取源码、写入补丁、创建 `/tmp` 复现文件、运行 Python 或 Node、执行聚焦的 pytest 或 Jest。一条调用内部可以包含管道、多个 shell 子命令或一段多行脚本；动作数按清单里的工具调用计算。

运行过程如下：

1. **准备任务文件系统。** 使用固定仓库与依赖环境，源码位于沙箱内的 `/testbed`。程序、依赖、源码、测试及 `/tmp` 复现文件都通过被测任务文件系统访问。
2. **创建沙箱。** 每个沙箱使用 2 vCPU、3072 MiB RAM。控制器在 guest 内建立任务的 PID namespace 和 chroot 环境，沿用采样镜像的环境变量。
3. **按策略提交命令。** 同一条轨迹内，工具调用顺序执行；不同沙箱可以并发。每次调用通过 `bash -o pipefail -c` 执行，文件修改和缓存状态在后续调用中延续。需要分叉时保存完整状态，再恢复子沙箱。
4. **保留终态并观察。** 所有选中轨迹结束后，保留各终态沙箱及分叉点快照，采集内存并比较终态文件，最后清理资源。

回放保留采样中的失败探索、失败测试和中间候选。两侧的一致性按同一路径的命令和终态文件核对；分支编号表示不同的采样延续，两条延续可以得到相同的最终补丁。

## 一条轨迹由哪些部分组成

**工具调用**是一次命令提交；**segment** 是一组连续工具调用；**rollout 或轨迹**是从初始仓库状态到某个终态的完整 segment 序列。共享执行的前缀仍属于每条逻辑轨迹。

三个任务都采用以下主干结构：

| 阶段 | segment | 内容 |
| --- | --- | --- |
| 第 1 段 | `read_repo` | 查看仓库、定位问题、运行最小复现 |
| 第 2 段 | Prettier 的 `read_typescript`；Sphinx 的 `trace_cpp_parser`；Xarray 的 `trace_index_state` | 深入追踪相关实现和测试 |
| 第 3–4 段 | `core_patch → core_verify` | 继续分析、形成候选修改、运行复现和聚焦测试 |
| 第 5 段 | `backbone_finish` | 主干的最后检查、补充修改和回归测试 |

第 2 段结束时的状态记为 **S1**，第 4 段结束时的状态记为 **S2**。下面是七条轨迹的逻辑关系；实际创建快照和沙箱的时机由策略决定。

```mermaid
flowchart LR
    A["第 1–2 段：问题调查"] --> S1["S1：early 起点"]
    S1 --> E1["early_1 的后缀"]
    S1 --> E2["early_2 的后缀"]
    S1 --> E3["early_3 的后缀"]
    S1 --> B["第 3–4 段：候选修改与验证"]
    B --> S2["S2：late 起点"]
    S2 --> F["backbone_finish"]
    S2 --> L1["late_1 的后缀"]
    S2 --> L2["late_2 的后缀"]
    S2 --> L3["late_3 的后缀"]
```

- **backbone** 走完五段主干，本身就是一条完整轨迹。
- **early_1–3** 继承前两段调查状态，各自探索修复方式。它们不继承主干第 3–5 段的修改。
- **late_1–3** 继承前四段，包括候选修改和当时的验证状态，再向不同方向补充。`backbone_finish` 中的新修改只属于主干终态。

**四条配置**固定选择 `backbone、early_1、early_2、late_1`；**七条配置**选择全部角色。四条配置重新构造并执行调度，实际创建四个终态沙箱。

## Prettier 的七条轨迹

任务处理 TypeScript 类型的重复括号与 indexed access，例如 `((A | B))[K]`、`((A extends B ? C : D))[K]`、`((keyof T))[K]`。工具主要读取 `src/language-js/needs-parens.js`、printer 和 parser，创建 TypeScript 复现文件，调用 Prettier CLI，并运行聚焦的 Jest 测试。

主干的实际源码补丁出现在 `core_verify`：在内层括号委托判断中加入对 `TSIndexedAccessType` 的处理，并创建 `parenthesizedType` 测试目录。`core_patch` 段仍以源码调查和复现为主。

| 轨迹 | 实际执行的区别 | 完整轨迹工具调用数 |
| --- | --- | ---: |
| `backbone` | 修改括号判断，新增基础测试，检查多层括号、数组与索引访问，再运行 TypeScript 类型相关 Jest | 29 |
| `early_1` | 侧重 union/intersection 的 indexed access；修改 `needs-parens.js`，用多种类型组合检查输出 | 21 |
| `early_2` | 侧重 conditional type；检查 AST 与括号辅助函数，记录 `no change yet`，结束时没有形成该源码修复 | 21 |
| `early_3` | 侧重 `keyof` 与数组、索引访问的组合；备份并修改 `needs-parens.js`，运行对应复现 | 21 |
| `late_1` | 继承候选补丁，扩展嵌套 union/intersection 测试，运行自定义测试及较大范围类型测试 | 32 |
| `late_2` | 继承候选补丁，增加 conditional type 的单层、多层括号和索引参数案例，查看快照输出 | 32 |
| `late_3` | 继承候选补丁，增加 `keyof`、链式索引和多维数组案例，重新生成对应 Jest 快照 | 33 |

Prettier 还有两段额外公共前缀：三个 early 分支都先执行同一个 `early_inspect`，三个 late 分支都先执行同一个 `late_inspect`，每段各四条命令。这使并发 TVCache 可以在 S1、S2 之外继续复用调查工作。

其完整路径形式为：

```text
backbone = read_repo → read_typescript → core_patch → core_verify → backbone_finish
early_i  = read_repo → read_typescript → early_inspect → early_i
late_i   = read_repo → read_typescript → core_patch → core_verify → late_inspect → late_i
```

路径和逐条命令见 [Prettier 回放清单](fixtures/rl-rollout/prettier-6604.json)。

## Sphinx 的七条轨迹

任务为 C++ 用户定义字面量补充解析能力。例如 `6.62607015e-34q_J * 1q_s` 带有自定义后缀，涉及数值匹配、AST 表示、表达式解析、渲染和标识符生成。工具主要读取和修改 `sphinx/domains/cpp.py`，调用 `DefinitionParser` 运行复现，并执行 `tests/test_domain_cpp.py` 中的聚焦测试。

| 轨迹 | 实际执行的区别 | 完整轨迹工具调用数 |
| --- | --- | ---: |
| `backbone` | 追踪 literal parser 和 AST，为数值、字符串、字符 literal 加入后缀表示与解析，再检查表达式和声明 | 35 |
| `early_1` | 从数值 token 和后缀词法切入；扩展 `ASTNumberLiteral`，修改数值解析，检查整数、浮点及普通数值后缀 | 25 |
| `early_2` | 从 AST、`describe_signature` 和 ID 生成切入；增加包装字面量的 AST 节点及后缀解析辅助函数 | 25 |
| `early_3` | 从表达式优先级、乘法和一元表达式中的后缀绑定切入；沿另一组调查命令构造包装 AST 的实现 | 25 |
| `late_1` | 检查十进制、指数、十六进制等数值形式；调整 `_parse_udl_suffix` 的匹配，运行表达式及完整声明复现 | 40 |
| `late_2` | 检查候选的字符串表示和 ID；同样追踪后缀正则的词边界问题，再检查声明与不同 ID 版本 | 40 |
| `late_3` | 检查字符、字符串、宽字符前缀以及内建数值后缀兼容性；调整后缀匹配并运行 C++ domain 测试 | 40 |

各分支都有自己的 `early_i_inspect` 或 `late_i_inspect`。即使部分分支最后采用相近的补丁，其调查命令和测试输入仍不同。

```text
backbone = read_repo → trace_cpp_parser → core_patch → core_verify → backbone_finish
early_i  = read_repo → trace_cpp_parser → early_i_inspect → early_i_finish
late_i   = read_repo → trace_cpp_parser → core_patch → core_verify → late_i_inspect → late_i_finish
```

路径和逐条命令见 [Sphinx 回放清单](fixtures/rl-rollout/sphinx-7590.json)。

## Xarray 的七条轨迹

任务处理 Dataset 索引状态不一致：`_coord_names` 中可能残留已经不在 `_variables` 中的名称，导致 `reset_index(..., drop=True)`、`data_vars`、对象表示或 groupby 路径出错。工具主要读取和修改 `xarray/core/dataset.py`，运行最小 Python 复现，以及 Dataset、DataArray、索引和 groupby 的聚焦 pytest。

| 轨迹 | 实际执行的区别 | 完整轨迹工具调用数 |
| --- | --- | ---: |
| `backbone` | 追踪变量、坐标、索引之间的关系；将坐标名与剩余变量取交集，加入回归测试，再调整部分测试预期并扩大验证范围 | 35 |
| `early_1` | 侧重 `drop=True`、被删除的维度与 MultiIndex；用 `coord_names.intersection_update(variables)` 清理坐标名 | 25 |
| `early_2` | 侧重 `DataVariables` 的长度、迭代及 repr；先扣除 `drop_variables`，再过滤不存在于 `variables` 中的坐标名 | 25 |
| `early_3` | 侧重 groupby 丢弃 NaN 后的索引清理；尝试在 `drop` 为真时从坐标名中移除 `drop_variables` | 25 |
| `late_1` | 继承交集修复，检查 DataArray 和 Dataset 转换一致性，调整 MultiIndex 回归测试的预期 | 40 |
| `late_2` | 检查 reset/drop/convert 参数组合与内部状态；调整测试，并将返回路径改为 `_replace_with_new_dims` 以重算维度 | 40 |
| `late_3` | 检查 groupby、残留坐标名与维度关系；调整测试和维度重算路径，扩大到索引、stack/unstack 等聚焦测试 | 40 |

Xarray 与 Sphinx 的分支结构相同，每条分支使用独立命名的调查段和结束段。

```text
backbone = read_repo → trace_index_state → core_patch → core_verify → backbone_finish
early_i  = read_repo → trace_index_state → early_i_inspect → early_i_finish
late_i   = read_repo → trace_index_state → core_patch → core_verify → late_i_inspect → late_i_finish
```

路径和逐条命令见 [Xarray 回放清单](fixtures/rl-rollout/xarray-6992.json)。

## 三种策略怎样执行相同轨迹

这里的 GRPO、BPO、并发 TVCache 标记本实验采用的沙箱调度方式。测量过程使用固定的路径和切点，执行工具与快照操作；模型奖励计算、策略更新不在此流程中。

### GRPO 独立并发执行

GRPO 为每条选中轨迹从相同初始任务文件系统创建一个独立沙箱，等待这些沙箱都准备好，再并发执行各自的完整路径。每条路径都重新执行自己的公共前缀。

以七条配置为例，`read_repo` 和任务调查段执行七次；`core_patch` 和 `core_verify` 在主干及三个 late 沙箱中各执行一次。运行中没有分支快照或子沙箱 restore，最终留下七个终态沙箱。

### BPO 先完成主干再并发执行后缀

BPO 首先只运行一个主干沙箱，执行顺序为：

```text
调查前两段 → 保存 S1 → 候选修改与验证 → 保存 S2 → backbone_finish
→ 从 S1 恢复全部 early 子沙箱
→ 从 S2 恢复全部 late 子沙箱
→ 并发执行所有 early 和 late 后缀
```

同一恢复组内的多个子沙箱并发恢复；early 组完成后才恢复 late 组，两组都准备好后统一开始执行后缀。此时主干已经完成，保留其终态用于观察。

因此 BPO 只执行一次前两段调查，也只执行一次主干上的候选修改与验证。它固定保存 S1、S2 两份快照；early 子沙箱从第 3 段开始自己的分支，late 子沙箱从第 5 段开始自己的分支。主干后续修改不会改变已保存的 S1、S2。

Prettier 的 `early_inspect`、`late_inspect` 位于分支后缀中，BPO 会在对应子沙箱中分别执行。

### 并发 TVCache 沿公共前缀树推进

并发 TVCache 将选中的 segment 序列构造成前缀树，每次按以下步骤处理一个节点：

1. 在当前沙箱中执行这些路径的最长公共前缀。
2. 如果后续发生分歧，保存当前状态；一个分组继续使用父沙箱，其余分组各恢复一个子沙箱。
3. 等这一节点需要的子沙箱全部 ready 后，并发推进各分组；每组继续递归处理自己的公共前缀和分歧。
4. 只有一条路径剩下时，执行到该路径终态。

包含 `backbone` 的分组优先沿用父沙箱；其它分组选择清单中的首条路径作为该分组的继续执行者。同名 segment 只有处于相同前缀中才复用，已经分歧的历史分别继续执行。

这使 early 后缀可以与主干的候选修改、验证同时推进；到 S2 后，主干结束段也可与 late 后缀并发。当前 `tvcache-parallel` 按节点同步恢复、按子树并发执行，其时序由 [调度代码](scripts/rl_rollout.py) 定义。

Prettier 的七条前缀树会进一步展开为：

```mermaid
flowchart LR
    A["公共调查两段"] --> S1["保存 S1"]
    S1 --> E["early_inspect 执行一次"]
    E --> SE["保存 early 调查后的状态"]
    SE --> E1["early_1"]
    SE --> E2["early_2"]
    SE --> E3["early_3"]
    S1 --> B["core_patch 与 core_verify"]
    B --> S2["保存 S2"]
    S2 --> F["backbone_finish"]
    S2 --> L["late_inspect 执行一次"]
    L --> SL["保存 late 调查后的状态"]
    SL --> L1["late_1"]
    SL --> L2["late_2"]
    SL --> L3["late_3"]
```

七条 Prettier 因此保存四次，比 BPO 多两次，但少执行四个 inspect 段，共十六条工具调用。四条配置只有一条 late 路径，其 `late_inspect` 后不再发生分歧，保存次数减为三次。

Sphinx 和 Xarray 的各分支调查段不同，前缀树只在 S1、S2 分叉。它们与 BPO 的工具执行量相同；区别在于 early 后缀能更早开始，与主干后续工作重叠。

## 实际执行量

表中的“段 / 调用”表示实际执行的 segment 次数和工具调用次数，已经扣除策略复用的前缀。数值同时适用于 IDAX 和 OverlayBD。

| 任务 | rollout | GRPO 段 / 调用 | BPO 段 / 调用 | 并发 TVCache 段 / 调用 | BPO 保存次数 | 并发 TVCache 保存次数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Prettier | 4 | 19 / 103 | 11 / 57 | 10 / 53 | 2 | 3 |
| Prettier | 7 | 35 / 189 | 17 / 84 | 13 / 68 | 2 | 4 |
| Sphinx | 4 | 19 / 125 | 11 / 70 | 11 / 70 | 2 | 2 |
| Sphinx | 7 | 35 / 230 | 17 / 104 | 17 / 104 | 2 | 2 |
| Xarray | 4 | 19 / 125 | 11 / 70 | 11 / 70 | 2 | 2 |
| Xarray | 7 | 35 / 230 | 17 / 104 | 17 / 104 | 2 | 2 |

GRPO 的保存和 restore 次数均为零。BPO 与并发 TVCache 都从一个 root 沙箱开始，四条配置恢复三个子沙箱，七条配置恢复六个子沙箱。一次保存可以派生多个 child，因此保存次数与 restore 次数不同。

共享前缀只执行一次时，其工具时间和 CPU 也只累计一次。工具累计时间将并行命令分别相加；任务墙钟还反映这些命令的重叠，以及沙箱启动、保存、恢复和调度，所以工具累计时间相近的策略也可能有不同的任务墙钟。

## 执行复用和文件页共享如何配合

策略层复用的是**已经执行到某个前缀的沙箱状态**。保存包含任务文件系统版本、RAM、CPU/设备状态、启动根盘及所需控制元数据；restore 将子沙箱恢复到对应切点，再执行后缀。

文件系统层决定这些状态和后续访问怎样占用物理内存：

| 对象 | 分支保存与恢复时的行为 |
| --- | --- |
| OverlayBD | 封存磁盘层，保留自然 guest 文件缓存；文件缓存随普通 RAM 保存并恢复到各 child，后续写入进入各自的可写层 |
| IDAX | 在持久封层后更新来源目录，把合格驻留文件页交接到共享来源并准备映射；普通 RAM 仍保存、恢复，child 重新关联文件来源，后续写入保持分支隔离 |

所以，GRPO 即使重复执行公共命令，IDAX 仍可让不同沙箱访问的不可变文件正文共享物理页；BPO 或并发 TVCache 即使省掉了重复命令，也仍要承担快照保存、恢复以及各 child 的内存成本。

结果表将 **保存前处理**与**完整快照保存**分开：前者包含冻结、持久封层，以及 IDAX 的来源更新和共享准备；后者还包含 RAM/device、根盘和元数据保存。逐项定义和分解见 [结果中的保存与 restore](RESULTS.md#沙箱快照保存与-restore)。

## 从说明定位到实际输入

| 入口 | 可以查看的内容 |
| --- | --- |
| [当前回放清单](fixtures/rl-rollout/) | 三个任务的全部路径、segment、命令及采样退出码 |
| [原始采样目录](../../motivation/experiments/exp3-RL-fork/workloads/) | 任务目标、模型消息、原命令和输出 |
| [轨迹调度器](scripts/rl_rollout.py) | 四条路径选择、最长公共前缀、BPO 时序、并发子树与计数规则 |
| [guest 工具执行器](scripts/sparse_agent_guest.py) | 任务环境建立、命令执行、退出码、CPU 与工具输出采集 |
| [逐工具记录](data/README.md) | 用 `sample_id、role、segment、step` 定位一条实际调用 |
| [保存记录](data/README.md)与[恢复记录](data/README.md) | 实际切点、保存分项及各 child 的恢复时延 |
| [一致性检查](data/README.md) | 两侧命令、终态文件和正常回放与 I/O 回放的对应关系 |
