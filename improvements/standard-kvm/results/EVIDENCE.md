# 早期对照与复算

当前组合及其上游对照见[标准 KVM 小图](CURRENT.md)。下列实验使用不同构建、图和等待规则，只在各自的同批分母内比较。[原文与详细表](../../REFERENCES.md)按阶段原路径从 Git 读取。下面的复算命令只读已完成的私有批次，输出位置须为本次新建的仓外目录。

## 历史选型

- [试采](evidence/opt_sampling.csv)和[页访问](evidence/opt_page_totals.csv)记录早期工作集。现行三题五图使用[独立摘要](../../../evaluation/workloads/graphs/digests.csv)和[工作负载手册](../../../evaluation/workloads/README.md)。
- [整图配对](evidence/opt_pairs.csv)和[分项比较](evidence/opt_comparisons.csv)按图、阶段、等待和内存预算分组。[物理共享](evidence/opt_pfns.csv)和[交接](evidence/opt_handoff.csv)各自使用独立诊断。
- [受控写回](evidence/opt_controls.csv)中，41 页覆盖诊断与 128 MiB 成本试验分开。原地址保留和省下正文写回是两个独立条件。

## 保存与交接

历史 opt19-next 的 W、T、B、TB 使用[片段配置](../../STATUS.md#历史写回与交接配置)。T 对已安装页尝试摘除，B 提前触发后台写回。每图各有两个完整创建，每个配置只有一份正式计时。

| 任务 | W 创建合计 ms | TB 创建合计 ms | W 整段 s | TB 整段 s |
| --- | ---: | ---: | ---: | ---: |
| Django | 1236.29 | 983.53 | 51.75 | 50.74 |
| Ruff | 9737.37 | 8004.32 | 187.36 | 184.59 |

[成本](evidence/handoff_controls.csv)、[配对](evidence/handoff_comparisons.csv)、[切点](evidence/handoff_cuts.csv)及[guest 读回](evidence/handoff_guest.csv)按[回执](evidence/handoff_receipts.csv)核账。Ruff 的后台写回使冻结前多写 836.00 MiB，冻结中少写 791.93 MiB，合计多写 44.07 MiB。不能用两次创建的差值推断完整 rollout 的稳定收益。

[行为分析](../../../evaluation/archive/checkpoint/behavior.py)按命令、文件代次和分支核对[改写](evidence/behavior_branches.csv)、[后继读取](evidence/behavior_rereads.csv)与[范围](evidence/behavior_ranges.csv.gz)。使用原始 opt17 事件流，不能与另一批次的物理页直接相连。原测量机可用以下命令复核。

~~~bash
set -euo pipefail
out=$(mktemp -d)
evaluation/run.sh behavior /data/idax-opt17 "$out"
for file in improvements/standard-kvm/results/evidence/behavior_*.csv*; do
    cmp "$file" "$out/${file##*/}"
done
~~~

旧交接成本另用 `evaluation/run.sh report /data/idax-opt19-next "$out"` 复算，核对[额外导出的摘要](evidence/handoff.sha256)。表名在仓库中加 `handoff_` 前缀。`pages.csv.gz` 按解压后的字节与导出比较。核对后仅清理本次新建的输出目录。

## 普通写回与块绑定

Django `g0r2 → g1r2` 中存在先写成、后分配盘块、再由后继读取的页。普通写回仍执行块写入。未证明可安全按引用提交、撤回写入或省去复制。[ext4 边界](EXT4.md)说明冻结、分配、提交、转换的先后约束。[按页统计](evidence/ownership_pages.csv)和[目标页](evidence/ownership_targets.csv)由 W 诊断得到。当前的按需 guest 文件后备与原位提交实验已撤回。

[所有权报告](../../../evaluation/archive/checkpoint/ownership_report.py)读取原 W 回执。早期公开页表缺少三个分支的 `guest_upper_read` 与 `guest_upper_mapped` 两类记录，原报告程序已经输出，合并时用同批回执补齐。新旧程序的七张表逐字节一致。

~~~bash
set -euo pipefail
work=$(mktemp -d)
data="$PWD/improvements/standard-kvm/results/evidence"
evaluation/run.sh ownership-report /data/idax-ownership.Ggwpfa4b/trial "$work/out"
(cd "$work/out" && sha256sum -c "$data/ownership.sha256")
for table in pages streams targets receipts; do
    cmp "$data/ownership_$table.csv" "$work/out/$table.csv"
done
~~~

## 文件生命周期

[短片段](evidence/edges.csv)以文件版本和最后成功写入为分母，先扣除截断、替换和[临时文件](evidence/temporary.csv)。[设备协商](evidence/devices.csv)决定是否能观察到块释放。Django 两路[共享核对](evidence/sharing.csv)中有 1,001 个整页同时出现 DAX 需求并稳定同帧。非整页及无观测项单独保留。

Ruff PATR 长图只有五代。按波统计[各保留根并集](evidence/unions.csv)，混合来源中的失效量无法直接折算成宿主已释放空间。[等预算分组](evidence/groups.csv)是布局估算。正式测量不带这些诊断。复算时分别使用当时短片段和长图的批次目录。

在[第 3 波](evidence/unions.csv#L5)，两个根共引 765,675 页。另有 82,181 页已被所有根放弃，但所在后备仍有活引用。478,601 页虽在引用它们的根里都标为空闲，索引仍保留读承诺。共引页和空闲页可以重叠。是否能释放后备还取决于块释放授权、活动映射和租约。

短片段用 `edges-report`。长图的 `--trace-layout` 和 `--trace-sources` 批次分别用 `layout-report` 和 `retained-report`。参数顺序和输入目录见[离线复算](../../../evaluation/checkpoint/README.md#离线复算)。

### 父代修改页的去向

在 [Ruff BPO](../../../evaluation/workloads/graphs/ruff-bpo.json) 的 `trunk1 → trunk2` 中，[重读表](evidence/behavior_rereads.csv#L7)记录了父代的 431,985 个修改页。后继成功读取 37,743 页，其中 26 页后来失效。以下分类使用同一批 opt17 的[逐页区间](evidence/behavior_ranges.csv.gz)，按 `end-first` 计页。

| 观测窗口结束时的状态 | 页数 | 复核方法 |
| --- | ---: | --- |
| 已随截断失效 | 117,318 | 筛选 `change_kind=T`，按 `origin, file_id` 分组共 96 个文件。其中 26 页在截断前读过，8 页只有缺页记录，117,284 页两者都没有 |
| 成功读过，未观察到失效 | 37,717 | 无变更且 `first_read` 非空 |
| 仅记录到缺页，未观察到失效 | 1 | 无变更，只有 `first_fault` |
| 没有读取、缺页或失效记录 | 276,949 | 三项均为空，用途未知 |

同一页可以先重读再截断。计算去向时按最终状态只计一次。其他分支仍能从 `trunk1` 出发，截断页数不能换算为已释放的后备空间。

## 版本回收

[回收核算](../scripts/account.py)以重放后的保留根、活动扇区和发布的实际分配为准。[首次写入](../scripts/first_write.py)另计整页、拼合和局部写，[迁移核验](../scripts/migration.py)检查来源代次与扇区覆盖。Ruff 同波两个兄弟根有 50,730 个整页交集，其中 277 页显式置零，50,453 页被两个根指向同一份新正文。实验减少了重复搬迁，尚无跨根物理内存或整图净收益结论。

使用 `improvements.standard-kvm.scripts.account`，参数次序与 `git show 74da178f:improvements/version-reclamation/results/MEASUREMENTS.md` 的「完整复算」一致。`candidates.csv` 和 `footprint.csv` 对照[全量摘要](evidence/versions.sha256)，其余十四张表对照 `9838113c:improvements/version-reclamation/results/` 中的同名文件。

## 分叉与历史检索

[保存点](../../../evaluation/archive/checkpoint/content_report.py)、[写入者](../../../evaluation/archive/checkpoint/writer_report.py)和[未保存分支](../../../evaluation/archive/checkpoint/branch_report.py)分别统计已封层内容、[写回窗口](evidence/writers_windows.csv)和[分支流](evidence/branches_streams.csv)。相同文件页可能来自同一继承版本，也可能是独立重写。仅在分支内容同时有效且后继实际访问时继续核对能否复用。

[封层检索](../scripts/matches.py)和[写回前检索](../scripts/writeback.py)分别以封层结果和当时可见的前缀为准。保留[候选分母](evidence/history_roots.csv)、[检索预算](evidence/history_budget.csv)和[提交时序](evidence/history_timeline.csv)供回归验证。未部署在线共享策略，不能把重复量计入节省的内存。

## 文件与 pmem 对照

[文件核算](../scripts/file_io.py)按真实来源、页版本和请求对齐。256 MiB 覆盖能验证旧值搬运和隔离。[配对表](evidence/file_pairs.csv)中缺少可比 Shale 整图成本的位置留空。[标准 pmem](evidence/file_pmem.csv)与[应用写入](evidence/file_real.csv)的分母不同。复查应用分支用[分支核算器](../scripts/file_workloads.py)和原始私有回执包。

## 宿主接口

定制宿主同一启动比较显式 on 和 off。原版 Linux 6.19.9 的嵌套宿主只验证兼容性。Django 关闭扩展后六对恢复均变慢，Ruff 的方向随轮次变化。后续[物理机换核](ACCEPTANCE.md#第三步验收)和[上游对照](CURRENT.md)单独报告。

在原测量机执行以下复算。启动探测与原版 Linux 嵌套环境的一次性搭建说明保留在 `74da178f:improvements/unpatched-host/results/MEASUREMENTS.md`。

~~~bash
set -euo pipefail
work=$(mktemp -d)
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.host_report /data/idax-h0-BRypIcW5 "$work/tables"
test "$(find "$work/tables" -name '*.csv' | wc -l)" -eq 16
for file in "$work"/tables/*.csv; do
    git show "9838113c:improvements/unpatched-host/results/${file##*/}" | cmp "$file" -
done
~~~
