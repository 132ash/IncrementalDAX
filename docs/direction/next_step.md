# 下一阶段优化计划 · 长程搜索中的增量文件共享

**先回答一个问题。父路与子路从同一份 RAM 快照恢复，模型权重又来自沙箱外部时，IDAX 相对 Static DAX 还能节省多少内存？**

本阶段先改 HF 输入与分叉调度，完成一次四路 TVCache 配对实验，再根据数据选择一项系统优化。第 1 节可以立即运行，第 2 至 4 节是开发与验收顺序，第 5 节列出后续论文实验。

[已发布结果](../evaluation/results/FAIR-RESULTS.md) · [HF 归因](../evaluation/analysis/fork-behavior.md) · [公平性协议](../../evaluation/ablation/FAIR.md) · [运行与审计入口](../../evaluation/ablation/README.md)

## 1. 生成工作清单

在仓库根目录执行。脚本读取已提交的 CSV 和[冻结计划](../../evaluation/ablation/plan.csv)，打印上一批的测量值，将新批次的工作清单写入本地实验目录。此步无需 VM、模型密钥或原始快照。

```bash
set -eu
export NEXT_DIR=evaluation/.artifacts/ablation/hf-next
/usr/bin/python3 -B - <<'PY'
import csv
import os
from pathlib import Path
from statistics import mean

def rows(path):
    with Path(path).open(newline="") as stream:
        return list(csv.DictReader(stream))

source = next(r for r in rows("evaluation/ablation/plan.csv") if r["scenario"] == "hf-tvcache")
history = rows("docs/evaluation/results/fair-metrics.csv")
for variant in ("A", "S", "C"):
    matched = [r for r in history if r["events_sha256"] == source["events_sha256"]
               and r["variant"] == variant]
    assert len(matched) == 2 and all(r["status"] == "PASS" for r in matched)
    print(variant, {k: round(mean(float(r[k]) for r in matched), 3)
                    for k in ("peak_gib", "gib_s", "elapsed_s")})

out = Path(os.environ["NEXT_DIR"])
out.mkdir(parents=True, exist_ok=True)
with (out / "cases.csv").open("w", newline="") as stream:
    writer = csv.writer(stream)
    writer.writerow(["source_events_sha256", "input", "parent", "variant", "restores"])
    for data, parent, order in [("stream", "restore", "SCA"), ("stream", "resume", "ACS"),
                                ("image", "resume", "SCA"), ("image", "restore", "ACS")]:
        count = int(source["forks"]) + (int(source["snapshots"]) if parent == "restore" else 0)
        for variant in order:
            writer.writerow([source["events_sha256"], data, parent, variant, count])
print(out / "cases.csv")
PY
```

**基线与问题来源。** A 是锁定版 AgentENV，S 是 Static DAX，C 是完整 IDAX。S 和 C 共用存储封层、独立写层和 RAM CoW。C 还允许增量映射和主动交接。[上轮六张快照图](../evaluation/results/FAIR-RESULTS.md#三项对照)中，C 相对 S 的峰值节省率中位数为 1.2%，HF TVCache 达到 20.3%。

- **输入影响。** 两个写后切点累计转换了 1,021.69 MiB 普通权重缓存。镜像源文件和运行期目标各占约 510.84 MiB。流式下载移除镜像里的权重副本。
- **调度影响。** [AgentENV 原版](../evaluation/analysis/fork-behavior.md#agentenv-怎样共享-ram)保存后让父 VM 原地续跑。父路保留的私有页可能与子路读入的快照页同时驻留。同点恢复使父路也能共享同一份干净 RAM 后备。

## 2. 按顺序实现两项改动

### 2.1 父路同点恢复

- [ ] 给[回放引擎](../../evaluation/rollout/replay/engine.py#L203-L233)增加父路策略。默认 `resume` 保持现有行为，`restore` 在保存、根盘及 DAX 证据采集完成后，退出原 VM，保留快照，再从同一快照恢复原父路和子路。三个系统共用这一策略。
- [ ] 在[运行时](../../evaluation/rollout/runtime.py)沿用现有的回收、恢复与会话重连。逻辑分支 ID 和剩余命令保持不变。让父路恢复与兄弟恢复按同一依赖并发发起，计入旧 VM 退出、排队、重连及首次工具耗时。
- [ ] 用[嵌套分叉用例](../../evaluation/rollout/tests/test_dag_replay.py)检查两种调度。预期均为 1 个冷根、3 次保存、4 条逻辑路径、4 次终验。原地续跑恢复 3 次，同点恢复 6 次。核对每个切点的逻辑父路、新旧 VM、快照 ID、RAM 后备和独立写层。

[Yucca §4.3–4.4](https://arxiv.org/pdf/2612.14394#page=6)通过转移 guest RAM 私有页所有权让父 VM 原地参与共享。这里用同点恢复测量可共享的范围，单列重启成本。若重启主导分叉时间，再考虑原地转移。

### 2.2 用外部字节流替换镜像内复制

- [ ] 从[锁定清单](../../evaluation/workloads/tasks/hf-model-inference/manifest.json)取同一版本的四个模型文件。保留 `image` 组的预置输入，为 `stream` 组[构建无权重镜像](../../evaluation/workloads/tools/prepare_hf_c4_images.py)，核验启动时 HF 缓存和目标目录均无权重。
- [ ] 在实验机外用只读 HTTP 服务提供锁定文件。下载组单独配置到镜像站的访问，更新[任务输入校验](../../evaluation/workloads/tools/task_inputs.py)和启动检查。两组用相同大小的缓冲区写临时文件，边写边算 SHA-256，核对权重长度 267,832,558 字节后原子改名。下载计入墙钟，记录传输量和耗时。
- [ ] 从原 HF TVCache 图各派生一张受控图。替换输入检查、`cp` 和 `cmp`，保留三个切点 `r1@2`、`r1@6`、`r2@5`、两次独立获取、后续加载和[服务终验](../../evaluation/workloads/tasks/hf-model-inference/verify.py)。两个目标版本各自只在本子树内共享。

新图各自锁定镜像、动作、预期反馈及摘要。`cases.csv` 中的 `source_events_sha256` 只用于追溯原图。同一输入的六组回放共用一张新图。保留 `fair-1215` 的任务清单、[前缀指引](../../evaluation/workloads/profiles/v2/dag4.json)和原始回执，保证历史结果可复查。

## 3. 运行一次配对实验

- [ ] 在[批次执行器](../../evaluation/ablation/run.py)给 `check` 和 `run` 增加 `--cases` 参数。指定清单时只读取清单中的组合，以输入方式关联新图，以父路策略控制回放。复用[现有审计](../../evaluation/ablation/audit.py)中的资源、清理和终验检查，单列物理恢复次数。默认 `ablation run` 仍执行历史 72 次矩阵。
- [ ] 将对应的核心用例加入下列模块。开发完成后从仓库根运行一次，覆盖调度、回执、版本继承和内存统计。

```bash
/usr/bin/python3 -B -m pytest -q \
  evaluation/rollout/tests/test_ablation_runtime.py \
  evaluation/rollout/tests/test_fork_timing.py \
  evaluation/rollout/tests/test_hf_memory.py
```

- [ ] 在 `cpu-15` 使用 `evaluation/.artifacts/systems-20261214/target.json` 和独立预制镜像。每 VM 2 vCPU、8 GiB，统一 DAMON、空闲页报告、根盘正文 Direct I/O 和初始镜像零驻留。模型等待为零，保留工具耗时与保存后 100 ms 停留。
- [ ] 新入口实现后的验收命令为 `evaluation/run.sh ablation run --batch hf-next --cases "$NEXT_DIR/cases.csv"`。执行器在启动前打印两张图的摘要、12 个组合和预计恢复次数，将本次回执写入 `$NEXT_DIR`。
- [ ] 按清单顺序执行，每个组合一次。先完成第一行的三次回放，用它们验证输入、调度和终验，再继续其余九次。已通过的组合直接复用回执。四路终验失败时保留原记录，区分任务失败和系统故障。

| 输入 | 父路 | 系统顺序 | 对照用途 |
| --- | --- | --- | --- |
| 流式下载 | 同点恢复 | S → C → A | 主结果，观察增量共享的剩余收益 |
| 流式下载 | 原地续跑 | A → C → S | 测量改变父路调度的影响 |
| 镜像内读取 | 原地续跑 | S → C → A | 对照上轮的输入与调度条件 |
| 镜像内读取 | 同点恢复 | A → C → S | 量化镜像源页的贡献 |

**交付三份文件。** 批次内保存 `cases.csv`、每次回放一行的 `metrics.csv`、每次保存一行的 `cuts.csv`。完成后分别为 12、12、36 行数据。原始回执留在实验机，结论和表格放入 [docs/evaluation/analysis/](../evaluation/analysis/)。

- 整图记录宿主峰值、GiB·s、墙钟、恢复次数和通过路数。每种组合给出 A、S、C 的绝对值，以及 C 相对 S 的节省率 `1 − C/S`。固定输入比较调度，固定调度比较输入。
- 切点记录保存停顿、交接耗时、基底与增量各自交接页数、RAM 快照正文、其中的全零正文、恢复到首次工具完成的耗时。沿用[切点提取](../../evaluation/ablation/analysis/fork_timing.py)的事件关联，按新图记录的文件身份更新[HF 解析](../../evaluation/ablation/analysis/hf_memory.py)。把累计交接量与同时驻留的内存分列。

## 4. 根据结果只优化一处

用第一组 S/C 的差值选择下表中最影响整图成本的一项。选定后保留基线回执，只在同一输入、调度及资源下运行有改动的版本。验收同时看正确性、目标开销和整图成本。

| 首批观测 | 优先改动 | 验收 |
| --- | --- | --- |
| 交接后 RAM 快照仍写出大量零页 | 关联[旧缓存释放](../../idaxfs/linux/idax/native_cache.c#L1412-L1468)与[暂停点脏位校验](../../IDAX_sandbox/src/firecracker/dirty_ranges.inc#L1-L40)，区分已重用页和确认可省略的零页，只给后者写 ZERO 记录 | 实写正文和保存耗时下降，释放后立即重用的数据在恢复后逐字节一致 |
| RAM CoW 已覆盖热页，交接耗时高且后继重读少 | 保持 `IDAX_INCREMENTAL_SEAL=on` 和 `IDAX_INCREMENTAL_DAX=on`，先单独关闭 `IDAX_CAPTURE_HANDOFF`。拆开[配置](../../evaluation/rollout/backends.py#L97-L99)和[回执判断](../../evaluation/rollout/vm/dax_evidence.py#L242-L249)，按需建立增量映射 | 保存至首个工具完成的时间缩短，同时比较峰值与 GiB·s |
| 多个后继重新装入同一版本，仍产生多份物理副本 | 沿[文件偏移到来源](../../idaxfs/linux/idax/native_block.inc#L136-L179)追踪重复页，定位覆盖字节最多的回退路径，只改这一条 | 同一未改区间指向相同宿主页框，局部覆盖只私有化改写页，兄弟分支读到原内容 |

优先查快照正文的依据来自[上轮 HF 内存层](../evaluation/analysis/hf-memory.csv)。三次保存的 RAM 正文合计均值为 S 2,062.31 MiB、C 2,072.51 MiB，其中两个写后切点的全零正文从 275.78 MiB 增至 1,063.76 MiB。若新图上的主要代价已经变化，按新测量选择。若差异主要来自镜像输入或父路调度，直接进入真实工作负载测量。

**本阶段完成条件**为 12 个组合都有回执，四路执行结果可核对，能分别说明输入和调度如何影响文件页驻留。用一张对照表记录所选优化改了什么、节省了多少、有哪些代价。单次筛查用于确定优化方向。

## 5. 后续论文实验

### 从真实搜索测量共享机会

[上轮 12 个分叉点](../evaluation/results/FAIR-RESULTS.md#切点与后继访问)中，9 个早于首次主要写入。C4 TVCache 的[整图 cgroup 写入量](../evaluation/results/fair-metrics.csv)平均为 11.81 GiB，三个切点新封存的有效数据合计平均只有 0.80 MiB。下一步关注第 1 轮的私有写入，经过选优和分叉后，有多少会成为第 2 轮多个后继共同读取的输入。

[Yucca 图 2](https://arxiv.org/pdf/2612.14394#page=3)统计的 13 棵 TraceML 搜索树和 10,849 棵 AgentRM 搜索树中，分别有 92.3% 和 84.6% 至少包含四条根到叶路径，61.5% 和 75.5% 的深度至少为五。用这组数据描述公开搜索树的形状，另在本地测量每次分叉的扇出、实际并发度和文件访问量。

[现有 199 条公开轨迹](../evaluation/analysis/trace-opportunities.md)中，18 条出现了非脚本产物生成后再使用的显式命令。用这些记录定位可能产生中间文件的工具阶段，再在 **Static DAX + 同点恢复** 上采集多分支文件访问。先冻结题目、搜索预算和评分规则，保留提前结束、失败和零复用的路径。

参考 [Yucca §6.2](https://arxiv.org/pdf/2612.14394#page=10)逐轮选优。每轮从同一状态派生四个候选，按公开测试或验证集分数选择下一轮父状态，平分按候选序号选。每棵树最多八轮，保留自然终止。每类先用第一题采集一棵树，第二题留到方案冻结后运行。

| 类别 | 首批任务 | 跟踪的运行期状态 | 验收与准备 |
| --- | --- | --- | --- |
| Coding Agent | RepoLaunch 的 [PDF.js #20957](../../evaluation/workloads/tasks/mozilla__pdf.js-20957/validator.json)、[DuckDB #23413](../../evaluation/workloads/tasks/duckdb__duckdb-23413/validator.json) | 依赖安装、转译、编译、链接与回归测试，区分继承的依赖和随补丁变化的产物 | 使用上游回归补丁和定向测试，补齐 DuckDB 镜像清单 |
| ML Agent | [MLE-bench](https://github.com/openai/mle-bench) 的 [Tabular Playground 2021-12、2022-05](https://github.com/openai/mle-bench/blob/main/experiments/splits/low.txt) | 候选自行选择特征处理和训练方法，记录落盘特征、模型及重复计算。只保留在进程堆中的特征计入 RAM | 接入固定数据划分和官方评分器。用训练集内的验证分数选路，最终提交单独评分 |
| 数据工程 Agent | [Spider 2.0-DBT](https://github.com/xlang-ai/Spider2/tree/main/spider2-dbt) 的 [playbook001、provider001](https://github.com/xlang-ai/Spider2/blob/main/spider2-dbt/examples/spider2-dbt.jsonl) | 跟踪 dbt 在 DuckDB 中实际物化的表、后续查询读到的区间、局部更新和重建 | 接入原始工程、数据库和官方结果校验，分开统计预置库与新写块 |

保存真实模型的动作、反馈、父子关系和评分，各系统回放同一棵树。逐题报告早停、失败和零复用路径。离线 TVCache 按[实测公共前缀](../../evaluation/rollout/offline_prefix.py)构造 DAG，BPO 式调度保留主干退出后三路续跑，GRPO 四路冷启作为无分叉对照。

### 量化 RAM CoW 之外的机会

先在 S 的同点恢复组，按不可变来源与 4 KiB 偏移跟踪同一版本。记录至少两个后继子树都读过的页、其中切点驻留的比例，以及 guest 淘汰后重读的页。区分实际 `read` 返回、`mmap` 触页和预读。初始基底和运行期数据分列，覆盖后只给改写范围分配新版本。

按[宿主页框采样方法](../../IDAX_sandbox/docs/measurement.md)，令 $n_p(t)$ 为活跃 VM 中可映射的运行期版本页 $p$ 对应的不同宿主物理页框数。全树按版本页去重，估算同时驻留的冗余量。

$$
R(t)=4\,\mathrm{KiB}\sum_p \max\{n_p(t)-1,0\}.
$$

在保存前、后继就绪、产物首次使用后和下一次分叉前同步采样，长阶段按固定间隔补点。图一按深度画复用量和切点驻留率，图二按实际并发度画冗余 GiB·s。逐页诊断与轻量计时分开。

### 系统对照与收益边界

- 主实验固定内存和 CPU 预算，逐步增加并发搜索组，报告每小时通过终验的任务数、P95 完成时间、超时、OOM 和峰值内存。连续评分任务另列得分分布。
- 在 A、S、C 之外加入[原生 Firecracker 快照](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/snapshot-support.md)与宿主 XFS reflink 根盘。S 用于同栈消融，相关工作分别讨论 [TrEnv-X](https://github.com/kvcache-ai/TrEnv-X) 和 [Picobox](https://arxiv.org/pdf/2612.16603#page=8) 的可写层。
- 案例分析用 Xarray、C4、[整文件编辑](../../evaluation/workloads/tasks/large-scale-text-editing/manifest.json)解释基底读取、私有输出、整文件重写时的退化。只针对观测到的瓶颈单独改变驻留率、并发重叠或覆盖比例，找出 C 接近或慢于 S 的区间。

### FAST 的核心对照

在引言和相关工作引用 [Shale](https://arxiv.org/pdf/2612.20824#page=12)，优先用作者的 Shale-Seal 实现做同机比较。两者都支持原位封层与跨代共享。要检验的是**在封层后达到相近共享率时，缓冲写省下的时间能否覆盖冻结、交接与 RAM 导出的成本**。

| 文件生命周期 | [Shale §3.2–3.4](https://arxiv.org/pdf/2612.20824#page=5) | IDAX |
| --- | --- | --- |
| 运行期写入 | 主路径使用 virtio-pmem 和 FS-DAX。KVM 按来源选择 EPT 映射，首次写已有 lower 页时向私有稀疏 upper 复制旧页。逻辑零区和已私有化范围直接写 upper。virtio-blk 是独立的兼容路径 | guest ext4 在[缓冲写](../../idaxfs/linux/idax/native_cache.c#L891-L939)或[可写映射缺页](../../idaxfs/linux/idax/native_cache.c#L1277-L1286)时将相应页私有化，普通脏页经块路径写回 |
| 保存与继续 | 在暂停点协调 RAM、设备状态与 upper，完成索引并原位封层。guest 文件系统沿用原生实现 | [冻结 ext4、封层、切换来源根](../../IDAX_sandbox/src/agentenv/broker_capture.rs#L181-L256)，将[合格的干净页](../../idaxfs/linux/idax/native_cache.c#L1412-L1468)换成来源映射，释放旧缓存。脏页、正在写回的页和被固定的页保留普通路径 |
| 后继读取 | 根据组合索引和 EPT 路由访问共享文件后备 | 改造后的 guest 文件缓存按 ext4 区间解析来源，同一 inode 可以同时包含共享区间和私有页 |

先对照已封存非零页的整页覆盖和部分覆盖，统计旧页读入量、复制量、写回量与包含同步的耗时，另测[空洞填充](https://arxiv.org/pdf/2612.20824#page=11)。若长链运行触发压实，保留仍读取旧版本的兄弟分支，比较[选择性压实](../../IDAX_sandbox/src/storage/shared_compact.rs#L60-L134)与全后缀压实的搬运量、物理副本数和暂停时间。原型实验标明实现范围，系统性能结论采用完整实现。
