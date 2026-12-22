# 代码修复中的整写与字节位移

2026-12-19 · [探索计划](../PLAN.md) · [逐路结果](rollouts.csv) · [原始调度](../../../idaxfs/performance/WORKLOADS.md) · [旧批回执](../../post-fork-sharing/results/trajectories/receipts.csv)

**Sphinx 的三个晚分支都先读后写整份源码，重写的 213 页没有一页能直接引用重建父版的对齐页。** 其中 204 页的完整 4 KiB 字节串仍在父文件中，只是相对旧位置后移了 56、57、73 或 90 字节。扩大对齐页指纹索引也找不回这部分。上一阶段在[同批兄弟间](../../post-fork-sharing/results/TRAJECTORIES.md)找到的 68 份额外副本，不能拿来充当写前已发布的来源。

## 有多少页留在原位置

沿用独立 QEMU 的 Prettier、Sphinx、Xarray 三道七轨迹任务。每题主干用来核对父版本，比较另外三个早分支和三个晚分支的终态变更源码。下表取 BPO 一次。并发 TVCache 独立复算，按角色各计数相同。**这两次调度使用同一批轨迹，不相加。**

| 任务与切点 | 再写文件数 | 继承排除页 | 纳入页 | 其中整文件相同 | 同偏移含整文件 | 仅非对齐找到 | 未找到 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Prettier 早 | 3 | 0 | 18 | 6 | 10 | 6 | 2 |
| Prettier 晚 | 0 | 18 | 0 | 0 | 0 | 0 | 0 |
| Sphinx 早 | 3 | 0 | 211 | 0 | 10 | 192 | 9 |
| Sphinx 晚 | 3 | 0 | 213 | 0 | 0 | 204 | 9 |
| Xarray 早 | 3 | 0 | 249 | 0 | 114 | 132 | 3 |
| Xarray 晚 | 5 | 83 | 346 | 0 | 164 | 175 | 7 |
| 各路事件合计 | 17 | 101 | 1,037 | 6 | 298 | 709 | 30 |

同路径同偏移覆盖 298/1,037 页，查这些父源码的其他对齐位置额外覆盖 **0** 页。278 个同偏移页来自 Xarray。其调查动作有历史退出码偏差，剔除该题后剩下 20/442 页。整文件相同的 6 页全部来自 Prettier 早分支的第二路。晚分支直接继承源码，留下的小文件共 5,678 字节，没有新的完整页分母。

在 17 份再写文件中，15 份的系统调用记录满足更窄的条件。对该路径仅观察到一次成功写入，返回值等于终态长度，且同一命令内在此之前见到一次返回值等于旧文件长度的成功读取。这 15 份有 896 个纳入页，295 个同偏移，579 个仅非对齐，22 个未找到。其余两份均为 Sphinx 早分支多次写入。不把读写长度和顺序当作截断、文件身份或内核取得稳定新字节的证据。

## 换成独立执行

GRPO 没有分叉快照，只与每条轨迹开始时的基底源码比较。三题早分支计数与上表相同。晚分支中，Prettier 的 18 页各路重新写过，6 页同偏移。Sphinx 的 213 页仍无对齐命中，201 页仅非对齐。Xarray 有 429 页，201 页同偏移。六组共 21 份文件、1,138 页，整文件相同 6 页，同偏移 341 页，其他对齐位置额外 0 页，非对齐 759 页，未找到 38 页。GRPO 在起点之后可能多次改写，不能把与基底的差异解释为最后一次写调用改变的范围。

## 证据边界

- [复算程序](../scripts/rollouts.py)复用[七轨迹解码器](../../post-fork-sharing/scripts/trajectories.py)，核对冻结清单、三份基底镜像和九批留存回执摘要、IDAX 与 OverlayBD 的终态字节、快照创建和恢复组顺序。每台 VM 2 vCPU、3,072 MiB，KSM 关。保留[原批验证偏差](../../post-fork-sharing/results/TRAJECTORIES.md#验证方法与偏差)。两侧 1,217 对工具调用中各有 207 次非零退出，102 对输出字符串不同。Xarray 同一调查动作实际退出 141、预期 0，GRPO 七次，另两种调度各一次。
- 早分支从调查后 S1 出发，这些目标路径未见前缀写入。晚分支用主干修改并验证后的 S2。只读提取初始源码，按清单里的字面替换重建 S2，核对写入步次、退出码和末次长度。再由 S2 应用晚分支的字面替换或保持继承，须逐字节等于实际终态。未执行记录中的命令。并发 TVCache 的 Prettier 另有一次共享调查，第一路继续，另两路恢复，核对调查未改目标路径。原切点没有保留独立的源码全文快照，S1 和 S2 都是有上述证据约束的重建值。
- 每行只取[终态变更清单](../../../idaxfs/performance/scripts/sparse_agent_guest.py)中至少一页、有同路径成功写、最后一次写返回终态长度的文件。继承且未写的完整页、短文件字节、纳入文件尾部字节、整零页分列。按非零完整页出现次数计，`unique` 为本路去重后的内容数，本批每路均等于 `nonzero`。未跨任务、跨兄弟、跨调度找来源。元数据筛选可能漏掉同大小同秒的变化，未覆盖已消失的中间版本、未纳入清单的构建输出或临时文件。
- `whole` 比较同路径文件全部字节，包含长度和尾部。每个纳入页依次查同路径同偏移、该任务重建源码中任意对齐位置、同路径任意字节位置。后三个命中计数 `same`、`other_aligned`、`shifted` 互斥，剩余记 `absent`。`shift_bytes` 记录新位置减首次匹配的旧位置。未找到仅说明旧文件里没有整段连续的 4 KiB 字节，不能推出整页都被改动。
- **本表没有封层命中或性能测量。** 缺少 inode 代次、写前稳定字节、逐页写回、后备授权与引用证明。无法判断按页少分配、少写或少留。若针对这类编辑继续探索，先看是否有足够多的同偏移重写和可固定的旧版本。对 Sphinx 这组位移，不扩展直接映射的对齐页索引。

## 复算与清理

从仓库根使用本机原有的 `idaxfs/build/sparse-agent-fixtures/` 与 `idaxfs/results/performance/20261202-agent-comparison/io/`，需要只读 `debugfs` 和 Python 3.11 以上。脚本拒绝已有输出目录。表内不含源码、命令、单页摘要或地址。

~~~bash
set -euo pipefail
out=$(mktemp -d /data/idax-history-rollouts-XXXXXXXX)
/usr/bin/python3 -B -m improvements.history-reuse.scripts.rollouts "$out/tables"
cmp "$out/tables/rollouts.csv" improvements/history-reuse/archive/rollouts.csv
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/history-reuse/tests/test_rollouts.py
rm "$out/tables/rollouts.csv"
rmdir "$out/tables" "$out"
~~~

逐组核对[原表](../../post-fork-sharing/results/trajectories/groups.csv)的非零页、零页、继承、尾部及短文件分母。54 行结果已核对，五项[回归检查](../tests/test_rollouts.py)通过。本次只读旧输入，无新增运行层、VM、快照或挂载。临时探针、解压副本及复算目录已清理，保留原批输入。
