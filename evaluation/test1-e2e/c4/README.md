# C4 · 可逆分片与跨分支重读

[主实验](../README.md) · [选题指引](../NEXT.md) · [采样序列](../../workloads/trajectories/c4/40N9xYUg/) · [冻结输入](../../workloads/graphs/rollout/c4/40N9xYUg/) · [目录约束](../AGENTS.md) · [任务与终验](../../workloads/tasks/c4/contract.py) · [单图工程验收](../../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)

**[默认版 kVXvC4gp](batches/kVXvC4gp/ACCEPTANCE.md)** 在索引交接后报告已空闲的小块，保留原 2 秒合并延迟。单次峰值 8.056 GiB，耗时 174.36 秒，相对 D 分别降低 11.23% 和 2.47%。[0.5 秒版 pHyXVrZU](batches/pHyXVrZU/ACCEPTANCE.md)峰值 7.683 GiB，耗时 180.27 秒。两版均未使用读后回收。[终验重叠与末波](batches/kVXvC4gp/rollout/terminal.csv)单独核算。

**[三图批 40N9xYUg](batches/40N9xYUg/ACCEPTANCE.md)冻结 3/3，计时通过 3/9。** BPO 两次保存都保留了同一版约 301 MiB 的分片，四路中三路实际使用。PaTR 完成四代，TVCache 只补一条，在 T2、T5、T9 分叉。BPO 的 I 峰值比 S 低 13.40%，比 D 低 4.60%，对 D 的保存时间增加 30.50%。PaTR 首代 S 的空间报告相差 4 KiB，未继续后五组。详见[分片与时间窗口分析](batches/40N9xYUg/ANALYSIS.md)和[公开表](batches/40N9xYUg/rollout/)。在仓库根运行 `evaluation/run.sh e2e verify c4`，核对表摘要、来源、分叉、保存、效果和缺项。

[独立工程批 ITKvs5XD](batches/ITKvs5XD/ANALYSIS.md)复用上面的冻结 BPO。三路已读完同版分片后，D、I 对齐 76,871 个完整页，两者普通缓存冗余均为 600.55 MiB。常规工具反馈窗口中单次最多确认两个脚本共 12 KiB 的 D/I 共享差额。见[分阶段成本、页证据与复算](batches/ITKvs5XD/ACCEPTANCE.md)。带探针回执只用于独立诊断。

[优化后单组复测 SDVhpHJd](batches/SDVhpHJd/ACCEPTANCE.md)用 [shared-reads 实验内核](../../../improvements/shared-reads/results/ACCEPTANCE.md)实际回放同一冻结 BPO 一次，跨批对照原 D 和旧 I，不计入正式三图通过数。

[独立预读复测 n8FhoSpj](batches/n8FhoSpj/ACCEPTANCE.md)使用 [DAX 预读内核](../../../improvements/dax-readahead/results/ACCEPTANCE.md)。一次无探针 I 单独计量，沿用原 D、原 I 和 SDVhpHJd 的已审核回执。用 `evaluation/run.sh e2e verify c4` 复算。 [顺序读回收复测 p21vxrkR](batches/p21vxrkR/ACCEPTANCE.md)使用同一预读实现，另外验证读后释放干净普通页。

[原生自动预读对照 xYcqxhTg](batches/xYcqxhTg/ACCEPTANCE.md)只恢复共享读取版的 Linux 自动预读，未启用读后回收。一次无探针 BPO 峰值 8.245 GiB，耗时 183.30 秒。按同一封存层身份核对[四版驻留](batches/xYcqxhTg/rollout/backing.csv)。

[减少查询与共享尾页 gOuhHhid](batches/gOuhHhid/ACCEPTANCE.md)对同图回放一次，耗时 171.90 秒，峰值 9.193 GiB。用[独立回执](batches/gOuhHhid/rollout/backing.csv)分开核对封存层、RAM 和并发进度。

[保存时报告空闲小块 xAnwZB8T](batches/xAnwZB8T/ACCEPTANCE.md)只在上版基础上增加对已空闲小块的报告。单次耗时 169.23 秒，峰值 8.329 GiB，并发均值 6.713 GiB。两版均保留原生自动预读，不做读后回收。见[保存时报告与实际导出](batches/xAnwZB8T/rollout/free.csv)。

[旧自动试点 rqWPq8JD](batches/rqWPq8JD/ACCEPTANCE.md)冻结 0/3，系统回放 0/9。BPO 终验通过 4/4，打包与还原之间有约 780 MiB 分片。命令同时处理日志，探针没有采集布局或触发保存。PaTR 首代另有一路压缩参数测试超时。保留该批的[原始分母](batches/rqWPq8JD/rollout/sampling.csv)和[逐路结果](batches/rqWPq8JD/rollout/paths.csv)。

## C4 与 Maven 的共享对象

| 问题 | [Maven](../maven/README.md) | C4 |
| --- | --- | --- |
| 要交付什么 | 离线构建 Log4j API 和 Core，交付日志脚本 | 编写压缩与解压两个程序。打包后每目录至多 30 项，单文件至多 15 MiB，解压原地还原文件名和内容 |
| 哪些数据已在基础镜像中 | 离线仓库包和 JDK 包 | `/app/c4_sample` 下的原始语料，共 9,898 个文件 |
| 哪些增量可能共享 | 实采父代解包的 Maven 仓库与 JDK，在多个后继中继续有效 | 由父代真实工具生成、保存时仍保留的分片或中间数据。后继必须读取同一版本 |
| 什么容易造成误判 | 最深分叉读到的可能是最早生成的依赖 | 子代独立压缩即使内容相同也是不同版本。解压原地改写或删除后，原版本可能失效。终验自行创建的临时分片也不计入工具共读 |

### 工程图 syh4IqGE 实际发生了什么

核对[冻结图摘要与回放回执](../../../improvements/current/results/c4-fork.json)及对应的两份仓外冻结图。主干前五条工具检查输入和方案，第六条写出两个脚本并执行 `py_compile`，随即保存。两路各自执行 9 条工具，修复脚本并在分叉后分别进行完整语料测试。S 的两轮回放各核对 28/28 份反馈，其中 4 份使用工程规则。没有 D / I 的物理页对照，不能把未测量的收益写成零。

原始机可复核已有工程回执，无需重新采样或启动 VM。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
B=/data/idax-c4-fork-syh4IqGE
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.replay.verify_fork "$B/tool-diagnostics-v2-env" |
    cmp - improvements/current/results/c4-fork.json
~~~

## 新批怎样执行

按[执行指引](../NEXT.md)先采自然主干。Codex 结合每条 TOOL 的真实读写、反馈和整路产物变化选择切点，按来源与前缀摘要指定续采。自动识别只提供线索。[原批逐工具分析](batches/rqWPq8JD/CUTS.md)中的 T5、T6 是该路候选，其他轨迹须重新判断。登记 [`--pilot c4 --codex-design`](../../workloads/SAMPLING.md#登记和在线采样) 后，用 `review` 查看真实历史摘要、工具读写和候选父链，用 `decide` 记录决定并恢复采样。单独指定 `--pilot c4` 仍使用旧自动调度。上游 A 采样与系统回放均为每台 1 vCPU、4096 MiB，每波最多四台。

| 顺序 | 本批 C4 的分叉方式 |
| --- | --- |
| BPO | Codex 从主干选择一至两处可继承分片且仍有后续工作的边界。核实前缀，保存后父退出。主干另计，单点另派四路或两点各派两路，同波执行 |
| PaTR | Codex 结合来源轨迹指定每代的比较边界，按本代真实进展选一个未提交的可继续父代，记录剪枝依据。每代四路，最多四代。[复用 BPO 决策](../../workloads/common/sampling/shared.py)仅限相同历史，仍须实际执行 |
| TVCache | Codex 从前两图指定四条完整提交及[早中晚三个分叉](../../workloads/TVCACHE.md)，依次分出 1+3、1+2、1+1 路。只补缺口，最多四条。逐路无模型复验，保留自然图及受控派生来源 |

整批冻结后用 `prepare c4` 制备。按 BPO、PaTR、TVCache 逐图执行 S、D、I 各一次冷启动整图回放，共 9 次。[回放不重现模型等待](../../workloads/REPLAY.md#模型等待与单机规格)。本轮省去页诊断、单独后缀和重复轮次，报告整组与后继重叠期内存、RAM 镜像、保存和恢复时延及工具结果。

## 怎样解释页缓存收益

[Maven 的 BPO](../maven/batches/tdBcsxQa/PAGE_CACHE.md)在三组同点看到 D 的 62.14 MiB 冗余，其中 39.41 MiB 有直接清除后重建证据。若 C4 有 `k` 路同时完整重读同一批 `B` MiB 的封存页，基线每路独占而 I 每页一份，最多可减少 `(k − 1) × B` MiB。例如四路重读 64 MiB 的共同页，理想差额为 192 MiB。这是条件示例，不是实测值。文件总大小、读字节数和读者数单独都无法证明节省量。

切点元数据可以核对分片的生成、留存和可见变化。整组峰值、块读及清除计数都无法直接给出物理副本数。若需要判断清除后同版重读和同帧共享，需另行取得[逐页证据](../../checkpoint/rollout/OBSERVATIONS.md)。新批九次回放仅报告本次观察，不能把镜像差额和峰值差额相减来推算重复缓存的贡献。

[表提取](scripts/summarize.py)与[仓内复核](scripts/verify.py)见[新批复算](batches/40N9xYUg/ACCEPTANCE.md#复算与检查)。旧批缺项表及[本地切点对照](tests/test_command_boundary.py)见[旧批复算](batches/rqWPq8JD/ACCEPTANCE.md#复算检查与清理)。历史工程回执保留原位，正式批不复用工程轨迹。
