# 1 · 在定制宿主上冻结性能基线

2026-12-21 · 计划，待执行 · [第二步，准备单次启动](BOOT.md) · [第三步，标准 KVM 优化与验收](OPTIMIZATION.md)

目标是在同一台物理机上，保留 IDAX 的共享、私有写和恢复语义，让只用标准宿主接口的版本达到或超过现在的性能。第一步要一次收齐换核后无法补测的对照。**本步结束时仍运行定制内核，不写启动项。**

| 组 | 物理机 | 构建和实际策略 | 用途 |
| --- | --- | --- | --- |
| K | `6.19.9-idax-asb-host` | 独立 C，`--host-source on` | 唯一性能目标，在本步测完 |
| K0 | 同 K | 同一制品，`--host-source off` | 只跑一次小样例，分离禁用私有接口的影响 |
| B | 换核前原有的 `6.19.9+` | 与 K 相同制品，`--host-source off` | 第三步原机关闭组 |
| O | 与 B 同一次启动 | 独立候选构建，强制 off | 第三步测优化后的差距 |

[上轮验收](../unpatched-host/results/REVIEW.md)只有同内核开关与嵌套功能证据。顺序读的缺页减少没有按比例变成耗时收益，Django 的恢复差异也未完成归因。本轮用 Xarray 和 Ruff，分开测文件读取、并发恢复和整图。旧数据仅供选点。

## 先锁定两个真实任务

在仓库根执行下面的离线校验。先记工作树差异和三份计划摘要。执行期间所有改动与结果另记。不得覆盖现有安装、冻结输入和他人批次。

~~~bash
set -euo pipefail
R="$PWD/evaluation/run.sh"
X=moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork
"$R" test
"$R" check
/usr/bin/python3 -B "$X/plan.py"
sha256sum "$X"/{task,rollouts}.json "$X"/segments/*/actions.tsv evaluation/workloads/graphs/ruff-bpo.json
~~~

| 输入 | 固定的实际工作 | 等待和整组内存 |
| --- | --- | --- |
| [Xarray #6992](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/README.md) | Python 索引修复、探索失败、聚焦测试。主干与早晚各三路，共 7 终态、17 个不同段、104 条实际工具动作 | TSV 无模型等待，固定 zero，30.5 GiB |
| [Ruff #7882](../../evaluation/workloads/graphs/ruff-bpo.json) | 保留从无产物到离线构建、检查与评分的 BPO 全图，90 次工具调用、4 次保存、16 次派生 | recorded，30.5 GiB |

**Xarray 的轨迹已存在，统一入口尚未支持。** 在执行本步时补适配。只导入现有命令，不请求模型，不用合成编辑或 Django 顶替。

1. 按 [task.json](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/task.json) 验证上游镜像与 `/testbed` 提交 `45c0a114e2b7b27b83c9618bc05b36afac82183c`。可复用[已有夹具的制镜方式](../../IDAX_sandbox/scripts/prepare-workload.sh)，只读使用本地底稿，固定实际 OCI manifest、环境、树和工具版本。旧脚本的文件元数据和可变标签不够。镜像及依赖须在重启后能从本地恢复。
2. 核对 [rollouts.json](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/rollouts.json) 的 SHA-256 为 `42a4dc63058f85820cfb04369da48a2a902ef49f738607ee71545fdcb8be4628`。按原段顺序和逐条摘要取 TSV，沿用[执行环境](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/guest-runner.sh)的独立 shell、pipefail、目录、超时和退出语义。保留工具原文在已有输入中，转换结果仅保留回放必需数据和反馈摘要。
3. 采用 C 的父退出语义。主干完成 `trace_index_state` 保存 S1，派生主干续跑与 early 三路。续跑完成 `core_verify` 保存 S2，再派生主干收尾与 late 三路。每波最多四路，核对两次保存、八次恢复和两个根的释放。比[历史六子回放](../../moti/results/exp3-RL-fork/xarray-6992/agentenv-balloon-off/bpo/summary.md)多两次主干恢复，不能拼接历史计时。
4. 在 [workloads](../../evaluation/workloads/README.md) 适配输入、图、反馈、策略与[入口](../../evaluation/run.sh)。为 Xarray 单独核对两处切点、父退出、波内拓扑与终态，扩展[策略审计](../../evaluation/workloads/runner/decisions.py)和[冻结图测试](../../evaluation/workloads/tests/test_entrypoint.py)，不要跳过原有校验。单独用普通构建 A 验证一次 Xarray，核对每步返回码、规范化反馈、七份最终 diff 和原聚焦测试结果。区分预期非零与环境错误，禁止把候选输出直接当参考。固定审核后的图摘要。Ruff 内部图摘要应为 `05bb29888d5825eccbdfd511f844000529f9b7981de971f576e979fc3884b650`。更新运行指引，重跑 test、check 和适配测试，原图和非本阶段默认行为保持不变。

## 一个自制 microbenchmark

复用 [4 MiB 文件与三种页序](../../evaluation/file_io/refault.py)及[文件诊断](../../evaluation/file_io/README.md)。执行时在[自制 C 夹具](../../evaluation/file_io/fixture.c)补低扰动计时模式，与现有探针模式共享输入、页序和校验。读前准备相同的接收缓冲与页号数组。按页执行一次 pread 或从只读映射复制一页至对应位置，校验全部输出，避免编译器省略读取。打乱顺序直接取原脚本生成的页号表，避免不同随机数实现引入偏差。固定非零文件，写者保存后退出。每种页序从独立的同内容封层开始，两个后继各读相同的 1,024 个 4 KiB 页。

| 页序 | 主要问题 |
| --- | --- |
| 每次 4 KiB 顺序 `pread` | 跨调用能否发现连续访问，单独计首个请求 |
| 只读 `mmap`，逐页取满 4 KiB | 首次映射和宿主页回收后重访的成本 |
| 同页集、种子 19 打乱的 `pread` | 错误预测、无用读量与额外 MMIO |

- 先左后右，记录左路读前的实际驻留，右路应为文件已驻留、该后继首次访问。**右路的三个完整读窗是微测性能对照**。用 guest 单调时钟，从首次取数到最后取数完成，另报首读、打开和建图成本、每 MiB 耗时与包含打开和关闭的总耗时。三段摘要核对放在窗外。关闭逐页跟踪、故障注入和强制回收。每次用新后继，不能对同一已热映射反复计时。
- 诊断另做一次。用 gate 查双路改写、旧根和孙代，用 refault 或包含同样验证的 ept 查错代拒绝、驱逐、重读、PFN 和目标缺页。先核实目标驻留从 1,024 页降到 0，再核对读完恢复共享。原脚本重开 guest 文件，VMM 绑定还在。另加一项仅 mmap 的保持映射重读，确认 VMA、guest PTE 和实际驱逐，条件未成立就列未覆盖。仅回收本次专属来源。跟踪只匹配本批 VM、有效绑定、代次与文件偏移，报告漏记、不同缺页页数、MMIO、标准调用和有效字节，保留随机反例。
- K 做三次独立计时，每次包含三种页序各一次。K0 只做一次三页序诊断与一次计时，避免增加整图。已有诊断中 Python 读窗、追踪及回收耗时不得填入性能表。若新建通用计时模式，放到 [file_io](../../evaluation/file_io/README.md) 并从统一入口调用，记录最终命令与摘要。

## 执行与预算

沿用[独立构建](../../evaluation/setup/README.md#宿主-kvm-接口实验) `unpatched-host/integrated`。核对构建清单、父构建与实际制品，确认除实验 Firecracker 外与当前 C 一致，on 与常规 C 同策略。有版本漂移时先在独立目录重新对齐，禁止用过期安装代表当前版本。用[独立探测](../unpatched-host/scripts/capabilities.py)确认 KVM API 12、EPT、只读槽、标准预填、ublk、cgroup v2 和私有接口均可用。

以下是现有诊断入口的调用次序。先确认 `file-build` 输出目录无人使用，已有匹配模块时按[上轮方法](../unpatched-host/results/MEASUREMENTS.md#重新实验)只编译本批 fixture。Django 仅为文件夹具提供载体镜像。实际执行按同一指引对诊断命令和 prepare 加独立 ioctl 追踪，探测进程单列。下列命令块在同一个 Bash 会话按顺序执行，任一错误先排查。

~~~bash
D=$(mktemp -d /data/idax-standard-kvm-XXXXXXXX)
S=improvements/unpatched-host/scripts
sudo -n /usr/bin/python3 -B "$S/capabilities.py" patched > "$D/host.json"
"$R" init "$D/diag" --host-source on
"$R" file-build "$D/diag"
"$R" prepare "$D/diag" C django
"$R" file-io "$D/diag" gate C gate
"$R" file-io "$D/diag" ept C ept1
~~~

每次正式计时使用新的绝对批次路径。以下示范 K 的一次 Ruff。其余单元套用同一绑定。Xarray 适配后预定用 `prepare BATCH C xarray` 和 `replay BATCH xarray-bpo C --wait zero --cap 30.5`，当前不可直接执行。

~~~bash
BATCH="$D/K-ruff-1"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
"$R" init "$BATCH" --host-source on
"${pin[@]}" "$R" prepare "$BATCH" C ruff
"${pin[@]}" "$R" replay "$BATCH" ruff-bpo C --wait recorded --cap 30.5
~~~

1. 固定 NUMA 0、8 至 54 偶数 CPU，逐 VM 2 vCPU、8 GiB，整组禁 swap。记录拓扑、调频、THP、KSM、挂载、内存压力、可用盘和后台负载。核对 C 的交接、压实、FLUSH、RAM ZERO、`demand_batch=Y`、恢复同步预算 131,072 B。读回每个 VMM 的 ready 和 exit、私有探测及登记、实际提示数、标准预填、KSM 未参与。首次启动前核实受管后备零驻留。不同单元不共用运行层、根或准备缓存。禁止清全局缓存、额外同步、预热或插入等待。
2. K 用三轮，每轮两图各一次，顺序为 Xarray→Ruff、Ruff→Xarray、Xarray→Ruff，串行共六次。每次整图单独统计。禁用外部跟踪、`--trace-*` 和 `--reclaim`。核验工具反馈、评分和终验、父退出、版本与绑定、RAM 审计、句柄释放及服务清理。逐页 DAX 需求和普通页回退只在独立诊断中核对。可复用[上轮核验逻辑](../unpatched-host/scripts/paired.py)，原脚本写死了图、等待和六轮开关，不能直接复跑。
3. **主指标**为每图 wall time（含规定等待和释放），每图全部 FORK 事件耗时的中位数，以及三种右路读窗。另报首波跨度（第一波派生中最早 FORK 开始至最晚结束）、单分支 shell 就绪、FORK 至首工具完成 P95、图内保存耗时中位数、CPU 秒、读写量、峰值和 GiB·s。准备、服务关闭与最终释放时间分列。P95 用最近秩，小样本接近最大值。按[第三步判据](OPTIMIZATION.md#怎样判断达到或超过)预先固定统计方式。
4. 换核前用 K 单独留一份 Xarray 首次四路恢复的诊断。只截到原波四路首工具完成，完整保留 S1 前缀和并发。采用与第三步相同的恢复分段和来源计数，保留正式图已有的低扰动时间戳作参照。若第一步已有等价分段回执则直接复用。严禁将诊断用时并入正式样本。
5. 每次有错读、隔离失败、错代、丢失反馈、清理失败或 OOM 就停下排查。保留失败、干扰与未覆盖项。一次有效的慢运行不得剔除。因明确环境故障中断只补相应单元，并保留前后证据。

## 交给第二步的材料

仓外权限 0700 的持久批次保留两图、各输入及工具摘要、制品清单与可重建副本、启动标识、配置、单元顺序、诊断、逐次数据及复算命令。仓内本阶段 `results/` 交付脱敏的 `BASELINE.md`、`baseline.csv` 和摘要清单，列出实际批次定位办法。重启前从回执独立复算六个 K 单元、三轮微测和 K0 小样例，确认第三步能按同一口径重放。

每批核对并释放本批进程、VM、快照、映射、打开文件、挂载、ublk、cgroup、追踪实例、临时编译和运行层，保留唯一输入及重启所需制品。**基线未齐、不能复算或仍有本批活动资源时，不进入第二步。**
