# 当前工作负载与采样方法

[下一阶段整图测试](../../improvements/agent-rollout/PLAN.md)沿用下表五张图和原预算，按臂提前制备镜像。[本次初测](../../improvements/agent-rollout/PLAN.md#真实任务初测范围)每图每臂只跑一次，统一 `--wait zero`。录制等待字段仅用于核对输入，过往带录制等待的数据不得并入。

历史对照使用两道软件工程题、[三张冻结图](graphs/)和两条从中裁出的真实应用片段。日常开发先用 Django 检查交接和恢复。Ruff 用于写回积压、候选覆盖率和多代编译产物回收。

[标准 KVM 历史基线](../../improvements/standard-kvm/results/BASELINE.md)选用 Xarray #6992 和 Ruff #7882。[Xarray 原轨迹](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/README.md)由统一入口无等待回放，保留 7 个终态。该批次两图都用 `--wait zero --cap 30.5`。Ruff 保留原 BPO 图、工具动作和等待记录，执行时不休眠。原有四图及历史成本矩阵不变。

[宿主 KVM 接口实验](../../improvements/standard-kvm/results/EVIDENCE.md#宿主接口)只改变 C 的宿主私有调用策略。用 `init BATCH --host-source on` 或 `off` 分批准备。原图 django-patr 和 ruff-bpo 分别沿用 `--wait recorded --cap 4` 和 `--wait recorded --cap 30.5`。另用 Django 生命周期和 4 MiB 封存文件核对物理共享、错误代次与回收重读。

另有[合成普通文件诊断](../file_io/README.md)。`file-io` 只复用执行器和镜像准备，采用固定输入、2 vCPU、8 GiB、整组 30.5 GiB，无模型命令和录制等待。`file-pmem` 单独运行标准 virtio-pmem。真实四图的[连续写统计](../../improvements/standard-kvm/results/evidence/file_real.csv)复用原录制等待回执。

[本地命令与等待优化](../../improvements/standard-kvm/results/ACCEPTANCE.md#本地命令与保存等待)沿用上述 4 MiB 文件和零等待，未改录制图。以独立批次运行普通 A、`--standard-combined buffered` 和 `--standard-tuned buffered`，分开记录首路与右路、内层读窗与打开关闭、写调用与 fsync、可执行与完整恢复。window 和 base 仅用于筛选。详见[构建与适用范围](../setup/README.md#同机读写与保存恢复)。

| 完整图 | 搜索和验收 | 冻结图规模 | 等额预算 |
| --- | --- | --- | ---: |
| [django-patr](graphs/django-patr.json) | Django #16819 索引迁移优化。四路起步，第 4、7、10 轮按分选择、剪枝和扩展，最多 13 轮 | 39 次工具调用，7 次保存 | 4 GiB |
| [django-tvcache](graphs/django-tvcache.json) | 同题跨批前缀复用，批大小 4、8、8。精确匹配开场命令和历史反馈，保留一个快照 | 136 次工具调用，2 次保存 | 2.25 GiB |
| [xarray-bpo](graphs/xarray-bpo.json) | 索引状态修复，主干两次保存各派生四路，七份终态 diff，聚焦测试计在原动作内 | 104 次工具调用，2 次保存 | 30.5 GiB |
| [ruff-bpo](graphs/ruff-bpo.json) | Ruff #7882 的 f-string 误报。第 1、2、4、6 轮预设分叉，每点派生三路，分波执行 | 90 次工具调用，4 次保存 | 30.5 GiB |
| [ruff-patr-long](graphs/ruff-patr-long.json) | 同题要求补回归用例，四路评分、选两路各派生两个后继，旧根滚动释放 | 44 次工具调用，8 次保存，实际最深 5 代 | 30.5 GiB |

[五图摘要](graphs/digests.csv)供入口测试独立核对。表中工具调用与评分、终验分开。TVCache 命中工具结果不能推断读到了文件页。上限是整组预算，每 VM 仍为 2 vCPU、8 GiB。Django 以迁移优化的正反例和回归测试终验，Ruff 先离线构建再查行为与 Rust 单测。参考补丁只供独立验收。

### Xarray 6992

[导入器](xarray.py)只接受锁定的 task、rollouts 和 17 个段。回放从原 TSV 解析命令并核对行号、逐条摘要和段摘要。[冻结图](graphs/xarray-bpo.json)只保存动作编号、反馈摘要、状态和必要的回放信息。沿用 /testbed，每步独立在 bash -o pipefail 下执行，300 秒 TERM，10 秒后 KILL。外层 320 秒保护 RPC。每条工具命令均保留，包括失败探索和 22 次 pytest。只在终态附加 git diff --binary 摘要。无额外评分或测试。

第一波完成 trace_index_state 保存 S1。第二波派生主干和 early 三路，主干完成 core_verify 保存 S2。第三波从 S2 派生主干和 late 三路。每波父退出后才允许下一波启动，释放已用根。原采样与两组历史 BPO 回执记录了 find 和两处 head 管道的不同退出码。这三处检查预先列出的退出码和对应完整反馈摘要，其余均单值校验。保留实际返回值。详见[基线说明](../../improvements/standard-kvm/results/BASELINE.md)。

使用本地 idax/xarray-6992 的固定 manifest。默认 prepare、inputs、validate 仍处理 Django 与 Ruff，Xarray 只支持显式准备与回放。以下路径须为空，父目录须允许服务访问。

~~~bash
run="$PWD/evaluation/run.sh"
batch=$(sudo -n mktemp -d /data/idax-xarray-XXXXXXXX)/run
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
sudo -n "$run" init "$batch" --host-source off
"${pin[@]}" "$run" prepare "$batch" C xarray
"${pin[@]}" "$run" replay "$batch" xarray-bpo C --wait zero --cap 30.5
~~~

普通 A 验证用另一批普通 init 和 A。上例使用原宿主 B。仅定制宿主 K 的基线使用 `--host-source on`。原候选 O 用 `--standard-restore both`，单页读取与恢复优化用 [`--standard-fast MODE`](../setup/README.md#标准-kvm-读与恢复优化)。比较时只替换 init 选项，均使用全新绝对批次，保持 C 与上面的零等待、预算、CPU 和 NUMA 设置。Ruff 对应 `prepare "$batch" C ruff` 和 `replay "$batch" ruff-bpo C --wait zero --cap 30.5`。

独立诊断在最后一条 replay 命令增加以下选项，每项单独准备。正式计时关闭所有追踪和回收选项。

- `--trace-fork --first-wave` 保留 Xarray 的 S1 前缀和四路派生，各完成首条工具后退出并释放 S1。Ruff 的同一选项只接受冻结的 ruff-bpo，保留 trunk1 的保存与退出、trunk2 的首次派生及原首条工具，随后退出并释放根。两个前缀均要求零等待和 30.5 GiB。
- `--trace-readers --first-wave` 仅用于私有接口关闭的 Xarray。加载对应 guest 的 file_rq.ko，记录四路首条工具内的实际直接读取和映射缺页。在同波退出前按来源、代次和页偏移比对稳定页框。分别报告基底和增量，未共同访问的页不参与同帧率计算。块读量只表示工具窗内整盘完成量。
- 只有需要定位 Ruff 后续波次时才单独加 `--trace-fork`，省略 `--first-wave`，按原图运行到末波并完成终验。按保存点和分支核对[恢复分段及 RAM 设备读量](runner/README.md#宿主私有来源接口)。整图诊断与正式整图计时分开。

### 为什么选 Django 和 Ruff

[试采](../../improvements/standard-kvm/results/evidence/opt_sampling.csv)中 Django、Matplotlib、Ruff 的动作期 guest 根盘写入约 3.48、17.96、4,242 MiB。Matplotlib 的预装扩展与新增写入没有补充独特模式。Django 有低写入、多后继和跨批次验证需求。Ruff 有大量新建文件、连续写入及冻结排脏。旧的 HF、C4、Xarray、PDF.js、Cython 批次不再进入当前成本矩阵。早期 Cython 基底的固定摘要仍用于制作 Ruff 的工具镜像。

### 两条短图

- Django PATR 取 `g0r2 → g1r2 → {g2r0, g2r1}`，保留旧父并核对两个后继。历史零等待记录中，`g1r2` 的 47 页里两个后继各重读 27 页，其中 25 页完整。实测时重新关联本轮文件代次和页号。
- Ruff BPO 保留无构建产物初态，取 `trunk1` 离线 Cargo 构建后立即保存，恢复后执行 `trunk2` 检查和评分再保存。重读末层的专门检查只进诊断试验。

[裁剪代码](../checkpoint/run.py)沿用原图命令、等待、工作目录、保存点和预期反馈。历史页事件来自零等待 C，当前成本回放采用录制等待。两类数据不可拼作同一页证据。

### 文件生命周期的长图

[Ruff PATR 长图](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)沿用 #7882、原评分和终验，额外要求补正反例回归测试。策略名为 `patr-long`，只接受 Ruff、宽度 4。首轮共享一次开场，再从四条路径中按三项检查的总分选择。第 4 轮起每 3 轮取分数至少 1 的前两条，各派生两路。同分按路径序号。第 31 轮为最后一次选择，第 34 轮结束。已结束者直接终验，无合格路径即停止。每波在本波保存、父退出后释放上一波根。[策略审计](runner/decisions.py)检查等待轮次、评分、排序、派生和释放。实际保存代数以冻结图为准。

## 采样与回放如何共用执行器

[runner](runner/README.md) 负责执行真实命令、保存、父退出、派生后继和回收。`sample` 由模型逐步决定动作，`freeze` 固定动作与预期反馈，`replay` 使用这份输入运行整张图。[checkpoint](../checkpoint/README.md) 只截取其中一段并附加观测。三条路径共享同一份镜像和任务定义。

## 输入准备

有本地镜像时，冻结图回放可直接按[运行入口](../README.md)执行。第一次配环境或验证任务时，先初始化独立批次，再运行以下命令。`inputs` 会访问外部源和本地 registry，获取参考输入、核验平台摘要，必要时生成 Ruff 离线镜像。`validate` 在单独的 A 中依次验证缺陷和参考修复。

~~~bash
run="$PWD/evaluation/run.sh"
batch="/data/idax-sample-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch"
"$run" inputs "$batch"
"$run" prepare "$batch" A django ruff
"$run" validate "$batch"
~~~

[输入定义](inputs.py)指定了镜像、Git 树、环境和启动断言。`localhost:15000/opt17/...` 是固定镜像名称。Ruff 初次制作还需要 [ruff_image.sh](ruff_image.sh) 指定的本地基底、编译器和依赖。镜像摘要不符时停止，禁止绕过检查。

## 如何采样

仅新增输入或策略时重新采样。须有模型调用授权和通过环境传入的 `EPCC_API_KEY`，禁止把值写进命令、配置或回执。采样器在上游 A 运行。[采样器](search.py)使用 [EPCC 配置](epcc.json)的 low 推理强度。[请求与预算检查](model_client.py)规定每次采样预算上限 2,000 万 token、4 美元和 8 个在途请求。预算是限额，实际费用看私有用量回执。

以下是独立选择，按需执行相应的一组。原始模型输出留在批次私有目录。`freeze` 核对输入并移除原始反馈、调用标识和响应，只保留重放必需的操作与摘要。

~~~bash
"$run" sample "$batch" django patr 4
"$run" freeze "$batch/sample/django-patr/graph.json" "$batch/frozen"
"$run" sample "$batch" django tvcache 8
"$run" freeze "$batch/sample/django-tvcache/graph.json" "$batch/frozen"
"$run" sample "$batch" ruff bpo 8
"$run" freeze "$batch/sample/ruff-bpo/graph.json" "$batch/frozen"
"$run" sample "$batch" ruff patr-long 4 > "$batch/sample.log" 2>&1
"$run" freeze "$batch/sample/ruff-patr-long/graph.json" "$batch/frozen"
~~~

新图先在 A 上用 `"$run" replay "$batch" "$batch/frozen/django-patr.json" A --cap 4` 验证。按路径检查命令、返回码、反馈、评分、终验和句柄释放，失败和剪枝纳入分母。审核通过再作为新阶段输入。保留原冻结图与摘要，逐项说明新旧差异。

Ruff 长图换用 `"$batch/frozen/ruff-patr-long.json"` 与 `--cap 30.5`。先验证 A，再按[运行指引](../README.md)用 C 诊断。已有冻结图时跳过采样和冻结，每次新采样另需授权。

同一张图的 C 诊断可以用 `--trace-sources` 查引用并集，或用 `--trace-layout` 同时核对 ext4 分配与文件分组。后者只在波末读取已封存的元数据。Django PATR 和 Ruff BPO 的 `lifecycle` 短片段另测写回、失效与恢复，保留原工具命令和录制等待。见[运行方式](../README.md#文件生命周期)及[统计边界](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)。

在 [`--trace-content` 诊断](../README.md#分叉后的内容重叠)中，Ruff 长图有三对同父保存点。Django PATR 只提供独立初始根和不同父根的双路对照。诊断读取封存正文，无法观测未保存的版本，不能用于成本回放。

在独立批次用 `--trace-writers` 代替 `--trace-content`，可将 Ruff 长图的成功写入、文件代次、冻结页与直接后继的自然读取对齐。保留录制等待、评分、剪枝与终验顺序。只有两条保存路径可以核对页内容。另两条的写入字节单列，不能按保存路径推算命中。[入口与限制](../README.md#分叉后的内容重叠) · [逐波窗口](../../improvements/standard-kvm/results/evidence/writers_windows.csv)

比较四图的未保存后缀时，改用独立的 [`--trace-branches`](../README.md#未保存的同父分支)。同波按非空父根分组。分开统计各路最后一条工具结束、整波首次汇合及剪枝终验后的页，区分已写入和尚能确认写回完成的版本。TVCache 跨批命中、BPO 下一波的第三路、单后继和独立初始根均不凑成同波兄弟。[多图诊断](../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)

`tasks/` 中的 Django 题面与清单供采样使用。Ruff 使用 [search.py](search.py) 中的任务描述和 [checks.py](checks.py) 中的验收逻辑。

[版本回收对照](../README.md#版本回收)复用上述 Ruff 长图与两个短片段。长图按录制等待、30.5 GiB 上限保留全部 19 条路径、8 次保存和 11 次终验。用 `init --versions` 在同一实验构建选择关闭、逐根释放、推迟或跨根复用。每批只运行一个配置，正式组不加载逐页探针，不启用布局观测或额外驱逐。冻结输入、评分、剪枝和释放顺序不变。

## 真实回放前的读写与保存恢复检查

[同机对照](../../improvements/standard-kvm/results/ACCEPTANCE.md#agentenv-同机小样)复用 django 镜像的[五种文件小样](../file_io/README.md#同机读写对照)。显式安装选项见[构建说明](../setup/README.md#同机读写与保存恢复)。核算每个读者、写入含同步、首次与增量保存及恢复到可执行和完整 FORK，读窗与诊断分开。此路径不更改冻结的 agent 轨迹、录制等待或内存限制，不自动启动 rollout。

### 标准宿主的补充测试

[冷启动和写入布局](../../improvements/standard-kvm/results/ACCEPTANCE.md#冷启动与写入布局)沿用 4 MiB 文件测试和五个零等待输入。选择 `--standard-lean`、`--standard-quick`、`--standard-swift`、`--standard-slim`、`--standard-holes` 或 `--standard-placement` 后加 `buffered` 复现本轮 RAM 策略。

[首保存后父机等待](../../improvements/standard-kvm/results/PARENT.md)沿用相同的五个零等待输入、核验与资源限制。用 `--standard-handoff buffered` 对照 `--standard-slim buffered`。独立的 `--standard-handoff-placement buffered` 对照 `--standard-placement buffered` 只复查顺序和打乱读，未运行整图。

[冷启动、写者恢复与增量冻结](../../improvements/standard-kvm/results/LIFECYCLE.md)沿用上面五张图，先跑 gate 和 ept-held 再计时。对照是 `--standard-handoff buffered`，单开 guest 加速 RCU 时追加 `--guest-expedited`，组合实验是 `--standard-wake buffered --guest-expedited`。每臂独立转换镜像，逐次清理并核验目标后备零驻留。保留第一张图和之后的慢启动，另列首次转换和核验耗时。启用加速会改变 guest 命令行和镜像缓存键，切换配置请新建批次。
