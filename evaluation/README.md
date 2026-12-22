# 应用采样与回放

[真实 Agent rollout 方案](../improvements/agent-rollout/PLAN.md)将对照上游 A 和标准 KVM 上显式选择的 IDAX C。[本次初测](../improvements/agent-rollout/PLAN.md#真实任务初测范围)只跑一轮，五张图每臂各一次，均显式传 `--wait zero`，内存上限按图设置。当前仅有[文件小图复核](../improvements/standard-kvm/results/CURRENT.md)。

统一入口是 [run.sh](run.sh)。[当前任务与图](workloads/README.md) · [构建与前提](setup/README.md) · [开关](../improvements/STATUS.md) · [文件生命周期验收](../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期) · [写回与交接验收](../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)

[标准 KVM 裸机实验](../improvements/standard-kvm/results/ACCEPTANCE.md)使用同机两次启动的 K 与 B/O。[Xarray 和 Ruff 回放](workloads/README.md#xarray-6992)都使用 `--wait zero --cap 30.5`，[4 MiB 计时](file_io/README.md#4-mib-计时)和缺页诊断分开。

## 从问题选择入口

| 要做的事 | 命令 | 代码归属 |
| --- | --- | --- |
| 选任务、采样和冻结 | `sample`、`freeze` | [workloads](workloads/README.md) 固定题目、镜像、操作图和预期反馈 |
| 在不同后端重放整张图 | `replay` | [workloads/runner](workloads/runner/README.md) 执行同一组命令、分叉与等待 |
| 验证 C 对宿主私有 KVM 接口的依赖 | `init BATCH --host-source on` 或 `off` | [独立构建](setup/README.md#宿主-kvm-接口实验)只允许 C。用不同批次运行 prepare、lifecycle、file-io 和 replay。[环境、命令与复算](../improvements/standard-kvm/results/EVIDENCE.md#宿主接口) |
| 标准预填与恢复顺序 | `init BATCH --standard-kvm both` 或 `--standard-restore both` | [独立候选](setup/README.md#标准-kvm-候选)强制关闭私有接口。回退 B 用新批次 `--host-source off`。常规 C 不受影响 |
| 单页读取、短提示与恢复排序 | `init BATCH --standard-fast MODE` | [六种模式](setup/README.md#标准-kvm-读与恢复优化)共用独立构建。先做[文件诊断](file_io/README.md#4-mib-计时)和[首波诊断](workloads/README.md#xarray-6992)，正式计时另开批次 |
| 同机 AgentENV 对照 | `file-io BATCH time-pread A pread` 等五种读写 | A 使用普通 init，C 选择[独立构建](setup/README.md#同机读写与保存恢复)。先过[小样对照](../improvements/standard-kvm/results/ACCEPTANCE.md#agentenv-同机小样)，不自动接入整图 |
| 核对冷启动和保存等待 | `init BATCH --standard-tuned buffered` | [单项与组合](setup/README.md#同机读写与保存恢复)均为实验安装。[历史小样](../improvements/standard-kvm/results/ACCEPTANCE.md#本地命令与保存等待)保留完整核验，未扩大 rollout |
| 查写布局和冷启动 | `init BATCH --standard-slim buffered` 或 `--standard-placement buffered` | [候选构建](setup/README.md#冷启动和写入布局)与[同机结果](../improvements/standard-kvm/results/ACCEPTANCE.md#冷启动与写入布局) |
| 查首保存后父 VM 等待 | `init BATCH --standard-handoff buffered` | [显式构建](setup/README.md#父机首次交接)及[两轮对照](../improvements/standard-kvm/results/PARENT.md)，布局复查用 `--standard-handoff-placement buffered` |
| 复查冷启动、恢复与冻结 | `init BATCH --standard-wake buffered --guest-expedited` | [独立安装与两组对照](setup/README.md#冷启动和冻结)及[分阶段回执](../improvements/standard-kvm/results/LIFECYCLE.md) |
| 冷映射小样 | `init BATCH --standard-cold file` 或 `--standard-cold near` | 仅用于[独立文件实验](file_io/README.md#4-mib-计时)，使用恢复版 guest，单列预读与标准预填 |
| 查保存慢在哪里、交接后 RAM 是否重复存页 | `diagnose`、`report` | [checkpoint](checkpoint/README.md) 从同一张图取短片段，复用上述执行器并增加观测 |
| 查截断、同址重分配、封存来源及双后继共享 | `lifecycle` | [文件和块诊断](checkpoint/lifecycle.py) 使用 C 与录制等待，输出到批次内的 `lifecycle/<任务>/C` |
| 查既有文件覆盖、填洞、双后继、copy-up 和页描述符 | `file-build`、`file-io`、`file-pmem` | [普通文件与 pmem 诊断](file_io/README.md) 使用独立合成输入和真实 guest。[对照验收](../improvements/standard-kvm/results/EVIDENCE.md#文件与-shale-对照) |
| 从已有回执复算文件改写、后继读取或页归属 | `behavior`、`ownership-report` | [行为分析](checkpoint/behavior.py)和[所有权报告](checkpoint/ownership_report.py)的[用法与数据](../improvements/standard-kvm/results/EVIDENCE.md#保存与交接) |
| 定版对比 | `suite`、`report` | 同一片段关闭诊断抽样后，比较创建时间、内存和 I/O |

例如，Django 只采样一次。整图回放使用 39 次工具调用和 7 次保存。分析交接只取两个保存点和两个后继，再核对写入的文件版本、DAX 来源和 RAM 正文。诊断片段与成本片段各有固定摘要。

## 日常只运行一次离线检查

在仓库根执行以下命令。无需 sudo、VM、网络和模型凭据。

~~~bash
evaluation/run.sh test
~~~

这些检查覆盖[图和命令入口](workloads/tests/test_entrypoint.py)、[片段、开关与恢复](checkpoint/tests/test_checkpoint_run.py)。其中已包含 `check`。只想查看五张图和四条片段的摘要时，直接用 `evaluation/run.sh check`。实际启动 VM 前另需核对构建与本地镜像。

修改某个模块时，用 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider 文件或目录` 选择相关检查。无需每次运行全部测试。

| 改动 | 按需选择 |
| --- | --- |
| 采样、冻结、反馈、DAX 或 RAM 链核验 | [workloads/tests](workloads/tests/) |
| 页归属、ZERO 与继承、冻结 I/O、统计配对 | [checkpoint/tests](checkpoint/tests/) |
| 宿主缓存、资源释放、网络隔离、持久 shell | [AgentSandboxBench/tests](AgentSandboxBench/tests/) |
| 复算上次交接的表格或重读数据 | [improvements/standard-kvm/tests](../improvements/standard-kvm/tests) |

## 在实验机准备独立批次

使用[已验证构建](setup/README.md)和已锁定的本地 registry。下列命令共用一个 shell，批次参数用绝对路径。`init` 要求新目录。`prepare` 创建或核对本批镜像缓存，放在计时之外。已有冻结图回放不访问模型。若本机缺少输入，先看[输入准备](workloads/README.md)。

~~~bash
run="$PWD/evaluation/run.sh"
batch="/data/idax-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch"
"$run" prepare "$batch" C django
~~~

## 开发时按问题选择最小对照

当前实现的短图是写回后交接。检查 RAM 去重时仅需下列 Django 对照。`diagnose` 依赖与实验 guest 同版的 `next_io.ko`。每个单元使用唯一目录，禁止复用失败目录。验证回退时才加 `django fault`。定位冻结时用 Ruff 的 `W` 和 `B`，组合时增加 `TB`。

~~~bash
"$run" diagnose "$batch" django W
"$run" diagnose "$batch" django T
"$run" report "$batch" "$batch/tables" --partial
~~~

部分报告用于诊断。检查 `targets.csv`、`pages.csv`、`next_io.csv` 和 `cuts.csv`。D 还需要新增原页身份、撤写、跨进程持有与免写回证据，当前工具不提供 D 开关。不要为开发中的每次修改重跑全表。

## 需要完整图时

`replay` 接受冻结图名或已脱敏图的绝对路径，指定 A / S / M / C。默认保留录制等待，`--cap` 设整组 GiB 上限。相同图和后端换参数时新建批次。单次结果位于 `$batch/replay/<图名>/<组>/result.json`，独立于短图套件。

~~~bash
"$run" prepare "$batch" ASM django
"$run" replay "$batch" django-patr M --cap 4
"$run" replay "$batch" django-patr C --cap 4
~~~

对[文件生命周期](../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)的 Ruff 长图，准备 `AC ruff`。新冻结图先以 A 验证，再以 C 观测。仓库中已核验的图可直接复用 A 回执，只准备 C 和运行最后一行。

~~~bash
"$run" prepare "$batch" AC ruff
"$run" replay "$batch" ruff-patr-long A --wait recorded --cap 30.5
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-sources
~~~

`--trace-sources` 仅用于 C 诊断，与 `--reclaim` 互斥。每波 VM 退出后，在释放旧根之前保存只读索引副本，记录释放前后的已发布硬链接与分配量。私有输出放在回放目录的 `source-trace/`。不复制正文，不延长正文引用。索引读写和观测开销计入该次诊断，不能直接用于成本配对。

### 文件生命周期

已有[复算输入](../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)时优先使用原批次。查同一保存点的文件与块关系时，在已有内核构建目录的机器上按[构建指引](setup/README.md)准备探针。给所需任务准备独立的 C 批次，按需执行以下入口。

~~~bash
"$run" lifecycle "$batch" django
"$run" lifecycle "$batch" ruff
~~~

长图需将失效范围与文件代次对齐时，在独立批次用 `--trace-layout` 代替 `--trace-sources`。该选项包含索引跟踪，额外读取冻结的 ext4 位图和 inode 元数据，核查本批目录、打开文件及映射。仅支持 C，与缓存驱逐和采样互斥。不加载逐页 guest 探针。两种诊断均不得参与成本配对。

~~~bash
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-layout
~~~

### 分叉后的内容重叠

在新的常规批次上运行已冻结的两张图。仅用于 C 回放，不与其他追踪选项、`--reclaim` 或在线采样合用。

~~~bash
"$run" prepare "$batch" C ruff django
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-content
"$run" replay "$batch" django-patr C --wait recorded --cap 4 --trace-content
~~~

[内容诊断](checkpoint/content.py)包含布局观测。每波 VM 退出后、释放旧根前，读取已封存的来源和文件有效尾部，页摘要只存于本批私有 `source-trace/`。它会读热后备并延长波间隔，不能用于计时、驻留或 I/O 成本对照。未保存的分支没有正文样本。见[结果与分母](../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

需要将同一次回放的保存页与写入进程、后继读及评分后驻留对应时，先[构建 writers 模块](setup/README.md#已有构建时)，另开常规 `opt19-next` 批次。以下选项已包含内容诊断，与其他追踪、采样、驱逐和非 C 组互斥。

~~~bash
"$run" prepare "$batch" C ruff
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-writers
~~~

[写入诊断](checkpoint/writers.py)另有 guest 事件环、冻结前扫描与宿主页表采样开销。只在原图已有剪枝终验且同父双保存的波次采集两轮页表。未保存路径只统计命令窗口内的成功写入和对旧版本的读。事件流、文件名末尾、进程与页表记录均限本批私有目录。见[写入归因与复算](../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

### 未保存的同父分支

用[独立构建](setup/README.md#已有构建时)的 `branches.ko` 和新批次。以下沿用原图切点和等待，逐图运行，选择需要的图即可。

~~~bash
"$run" prepare "$batch" C django ruff
"$run" replay "$batch" django-patr C --wait recorded --cap 4 --trace-branches
"$run" replay "$batch" ruff-bpo C --wait recorded --cap 30.5 --trace-branches
"$run" replay "$batch" django-tvcache C --wait recorded --cap 2.25 --trace-branches
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5 --trace-branches
~~~

仅用于常规 C 的离线回放，与采样、驱逐及其他追踪互斥。新选项保留封存根观测，在普通写与自然写回时分别记录有效字节摘要，按[事件格式](checkpoint/probes/README.md)核对命令、写回和后续读。它不采样宿主页框，不增加保存、刷盘或等待。处理摘要会扰动执行与缓存，不能用于性能对照。私有事件和页摘要须留在仓库外。见[多图复算与边界](../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。

## 定版后的成本对照

仅在需要重做定版对照时使用。`suite` 先检查六个诊断单元，锁定构建、参数、图和输入，再对 Django 与 Ruff 分别执行 A、M、C、W、TB。每格只采首份有效结果。以下从新批次开始，已完成的有效诊断不要重复执行。

~~~bash
"$run" prepare "$batch" ACM django ruff
for cell in django/W django/T django/fault ruff/W ruff/B ruff/TB; do
    "$run" diagnose "$batch" "${cell%/*}" "${cell#*/}" || break
done
"$run" suite "$batch"
"$run" report "$batch" "$batch/tables" --preserve-mounts
~~~

最后一条在删除运行目录前固化挂载证据。先核对反馈、构建、资源释放和回执，再清理本批临时文件。新结果写入 `improvements/<阶段>/results/`。已有数据按[复算说明](../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)处理。

## 支持目录

- [setup](setup/README.md) 管理实验构建和内核模块。[AgentSandboxBench](AgentSandboxBench/README.md) 提供 VM 服务及宿主测量。[页探针](checkpoint/probes/README.md) 随保存和恢复诊断维护。
- [shale](shale/README.md) 是独立稀疏文件对照，按需运行。

`optimization/` 只原址保留[长程实验计划](optimization/README.md)与[受保护的后续计划](optimization/opt19/NEXT_PLAN.md)。其中的命令与链接属于编写时的目录结构。[现行位置](../improvements/REFERENCES.md)单独维护。

## 版本回收

[实验安装](setup/README.md#版本回收实验)仅用于 C。普通 `init` 仍走原安装。可选 `--versions off` 为同构建关闭组，`discard` 开启标准块释放，`defer` 在释放上允许推迟一次，`reuse` 在释放上允许复用已提交的同源搬迁。推迟和复用分开测。每组使用新的绝对路径，执行同一条回放命令。

~~~bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
mode=discard
batch="/data/idax-version-$mode-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch" --versions "$mode"
"$run" prepare "$batch" C ruff
"$run" replay "$batch" ruff-patr-long C --wait recorded --cap 30.5
~~~

正式组只取设备计数和已发布文件的分配量。诊断另开批次，在最后一行加 `--trace-layout` 以核对冻结位图、迁移和同时驻留。两种整图索引诊断在实验构建上均附加原生写入与释放顺序，只有布局诊断能供[完整复算](../improvements/standard-kvm/results/EVIDENCE.md#版本回收)。短片段另开 `discard` 批次，准备 `C ruff django`，运行上述两条 `lifecycle` 命令。独立 RAM 校验在计时后完成。核对回执与本批资源后清理运行层、准备缓存和复用目录。原回执和索引保留在私有目录。
