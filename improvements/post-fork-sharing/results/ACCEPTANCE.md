# 分叉后内容共享的诊断验收与复算

2026-12-19 · [目标方案](../PLAN.md) · [真实负载探索](../EXPLORATION.md) · [常规 C](../../STATUS.md)

**保存点内容诊断通过。** Ruff 独立修改阶段仍有超出整文件匹配的候选，尚无在线合并、内存节省或加速证据。保留显式诊断，默认 C 不变。

**[多图和未保存分支验收](BRANCHES.md)部分通过。** 新增显式 `--trace-branches`，将工具结束、原波次汇合和剪枝后分开计量。Ruff BPO 在工具阶段也有整文件之外的大量重复，后续读者有限。Django TVCache 的这部分主要由 Git 写入，Django PATR 两组同父后缀没有合格的整页。另核对了[相同七轨迹换调度](TRAJECTORIES.md)和[非编译任务输入](BRANCHES.md#相同轨迹与非编译对照)。未证明同时驻留的净收益，暂缓提前发布。下文保留早期批次口径，现阶段取舍、复算与清理见多图验收。

**后续[写入归因与时间窗口验收](WRITERS.md)部分通过。** 另开 Ruff 长图 C 批次，确认评分阶段的写入者、评分后双侧驻留样本和直接后继的需求读。第 3 波仅页匹配的新内容中，53.86 MiB 在采样时双侧驻留且已写回，到两侧冻结前扫描均能确认原页连续保留的为 0。保存后双侧均有 DAX 需求读的为 5.37 MiB。保留独立的 `--trace-writers`，暂不提前发布。尚缺持续时间、净收益与跨任务验证。下文和原三张表保留首次内容诊断口径。

## 这次验收什么

检验已有冻结工作负载是否能区分旧版本、相同整文件和不同文件中的相同页。只接受同次回放中有独立新后备、无压实搬迁的保存点，核对父子关系、原定释放顺序、逐项反馈、开关、内存上限、已提交 RAM 摘要与服务退出。没有改变 ext4、OverlayBD、VMM 或 KVM 的读写与恢复路径。

## 诊断入口

使用 `opt19-next/integrated` 构建 `6be21be02761…`，每 VM 2 vCPU、8 GiB，按原图录制等待，Django 整组 4 GiB，Ruff 整组 30.5 GiB。使用 C 的 Hybrid、增量封层、自动选择性压实、主动安装、DAMON 与空闲页上报，KSM 关闭。原镜像和预期反馈随[冻结输入](../../../evaluation/workloads/graphs/)核验。仅覆盖同机恢复，不测断电。

新增 [`--trace-content`](../../../evaluation/workloads/runner/run.py) 显式诊断，沿用[波末退出屏障](../../../evaluation/workloads/runner/engine.py)和[冻结布局](../../../evaluation/checkpoint/lifecycle.py)。[记录器](../../../evaluation/checkpoint/content.py)在旧根释放前按不可变来源身份、代次和长度读取每个物理整页，对文件有效尾部单独取摘要。没有给 VM 增加命令、预热或等待。读取会改变宿主缓存和波间隔，**无性能测量**。所有单页摘要、索引和文件布局留在私有批次，表内没有单页标识。

## 结果与边界

两图各做一次完整诊断。Ruff 19 条路径、44 次工具调用、39 项评分、8 次保存与释放，终验 7 通过、4 失败。Django 13 条路径、39 次工具调用、27 项评分、7 次保存与释放，终验 4 通过、2 失败。失败均符合冻结反馈。两图均通过逐路径反馈、独立上层、恢复、退出与 RAM 摘要核对。开关读回为 `handoff_mode=0`、`count_writes=N`、`discard_handoff=N`、`discard_sample=0`，没有压实或迁移。

| 观测集合 | 本代有效映射页 | 其中完整文件页 | 排除全零后 | 跨分支可少留 | 整文件之外可少留 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ruff 三波同父双保存，按事件累计 | 1,234,972 | 1,210,005 | 1,204,856 | 190,691 | 135,450 |
| Django 四个独立初始根 | 10,086 | 4,860 | 4,860 | 3,561 | 0 |
| Django 两个不同父根 | 138 | 88 | 88 | 7 | 5 |

用[上一阶段的布局解析器](../../file-lifecycle/scripts/edges.py)独立核对 Ruff 六个兄弟根的完整非零页数与跨分支新内容交集，三对分别为 150,095、14,523、26,073 页。保留第一波高值和后两波低值。完整数据、逐波占比与[继续条件](../EXPLORATION.md#结论与下一步)分开列示。单根保存点在逐根表保留，不计入成对分母。

现有诊断无法看到从未保存的分支和已覆盖版本。没有实测候选页的自然重读、共驻、写回前后时序、合并成本或新增隔离语义。下一步只在 Ruff 双方修改的场景检查有效复用窗口，暂不扩大采样。

## 复算

在仓库根使用本机留存的诊断批次。复算只需回放目录下的 `result.json`、`ram-verified.json` 和 `source-trace/`。重新测量时按[运行指引](../../../evaluation/README.md#分叉后的内容重叠)准备新批次并回放两张冻结图，使用新批次根路径。文件块分配、构建产物和写回时机可能变化，新批次无需逐项复现旧数字。

~~~bash
batch=/data/idax-share-Flm4OgPA-C
out=$(mktemp -d /data/idax-share-tables-XXXXXXXX)
sudo -n /usr/bin/python3 -B -m improvements.post-fork-sharing.scripts.measure "$batch" "$out/tables"
for table in receipts roots comparisons; do
    cmp "$out/tables/$table.csv" "improvements/post-fork-sharing/results/$table.csv"
done
~~~

最后的逐字节对照仅适用于原批次。[复算程序](../scripts/measure.py)会拒绝已存在的输出目录。核对结果后移除自己新建的临时表目录。

### 表中每一页怎么计

- [输入和回执](receipts.csv)记录逻辑图、实际构建、结果文件、波次清单与按文件名排序的索引摘要。清单中另含布局、正文指纹流和有效尾部指纹流的摘要。按原图核验反馈与失败，再查保存、恢复和释放。
- [逐根表](roots.csv)的 `mapped` 为本代新来源仍在块索引中的 4 KiB 页。按 [radix 解码器](../../../evaluation/workloads/runner/source_ranges.py)核验每页八个扇区连续、对齐且唯一。只从增量 inode 表页中找到的已分配普通文件取完整页，检查已初始化 extent、有效大小和块位图。`outside = mapped − full` 含元数据、尾页、未归属页等，无法仅靠该差额区分。全零页单列。检查点间消失的页和未保存的路径均不在这个分母里。
- `installed` 是这次保存主动安装的所有增量页数。两路取较小值只能给出两边都被安装的上限，不能当作相同页数或者同时驻留量。
- [分组表](comparisons.csv)按分支先去掉同一摘要多次出现的额外副本 `local`，再排除在基底后备或该路径任一祖先保存时的有效盘块映射中已见的摘要 `old`。`earlier_only` 是其中在直接父根已找不到的部分。旧集合有意包含非文件块和已释放版本，尽量避免高估兄弟新生成的数据。命中旧集合不能据此授权共享。
- 余下 `novel` 按内容跨分支比较。完整文件以字节长度、依次排列的整页摘要和末尾有效字节摘要判等，空洞按零读。对同一页内容，每个分支只保留一个节点，有相同整文件则相连。先给这些连接消掉的副本记 `whole`，每个连通分量保留一份，多出的分量记 `partial`。在双分支中，`different_lba` 是 `partial` 中找不到任何同址匹配的子集。四路不作两两相加。
- 核账恒等式为 `nonzero = local + old + novel`，`novel = keep + cross`，`cross = whole + partial`。页数除以 256 得 MiB。所有正文相等判断均为 SHA-256 候选，没有逐字节重读或实际绑定验证。数值只表示所观测集合内消除重复正文的理论空间。

## 检查与清理

首次准备镜像时，外层私有临时目录没有工作组通行权限，Firecracker 启动失败。核对服务退出后清除该批，改用统一入口直接在 `/data` 创建独立批次，两份镜像均通过准备。未放宽权限或改变负载。两图合计 32 条路径均已退出，15 个保存句柄均按图释放。准备与回放的清理回执均无进程、挂载、设备残留或错误。核验本批无打开文件和映射后，已清理托管 RAM、运行层、准备缓存、临时表和日志。仓库外保留约 255 MiB 私有复算输入。清理后按上述命令重算，三张表逐字节一致。

在仓库根运行以下检查。统一入口 12 项通过，含入口在内的选定测试共 106 项通过。布局、文档链接、脚本及变更检查通过。19 份既有计划或阶段入口与本阶段新计划的摘要一致。

~~~bash
evaluation/run.sh test
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation/workloads/tests evaluation/checkpoint/tests improvements/post-fork-sharing/tests
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
git diff --check
~~~
