# ITKvs5XD · C4 独立页诊断验收

> **历史批次。** 本批诊断的是共享读取优化前的复制路径。本页保留当时的 I 和原始对照。当前默认版见[最新 C4 BPO 数据](../../../ACCEPTANCE.md#当前默认-idax-的-c4-bpo-结果)。

2026-12-30 · [结论与优化空间](ANALYSIS.md) · [表摘要](rollout/SHA256SUMS) · [原计时验收](../40N9xYUg/ACCEPTANCE.md)

**诊断通过 3/3，原正式对照仍为 3/9。** 本批经用户单独授权，只诊断原冻结 BPO。检验 D 主动清掉的页是否被多个后继各自补回，I 的共享项是否在复制过程中保留下来，以及整组差额出现在哪些阶段。要求源图和正式批一致，原始指令与反馈核验通过，三组真实运行、无遗漏探针记录、可识别同版页、可分离普通缓存与源映射，成本仅从原无探针回执复算。

## 配置和边界

- 原轨迹批 40N9xYUg，正式回执 gVrjN825，新工程批 ITKvs5XD。复制原三图和清单，保留三图准入。BPO 图摘要为 `4dcd9e11f6b566ef362196cf92adaac8111dd1ec269d30e7e1c1588a3b8ac524`。首个诊断启动前，独立登记图、构建、探针、S/D/I 顺序、一次整图、三个读者、观测时点、失败保留和排除计时。登记文件 SHA-256 为 `0fd5b51018e8e36dfcea3f37fc0ddbb303a57b535bbe441bc1056834d8957245`。
- 与原批相同的 standard-kvm-clear 构建，CPU 8–54 偶数、NUMA 0、每 VM 1 vCPU 和 4096 MiB、组限 12 GiB、零交换、每波至多四路、零模型等待。各组使用同一批制备的只读镜像后备，分别冷启、连续 20 个安静区间、后备零驻留。S 为原版，D 开启 clear_cache，I 开启 handoff_mode=3 和 discard_handoff。未增加工作负载命令、预热或等待，未独跑后缀。
- 工程批不调用模型。S、D、I 均完成 17 条 TOOL、5 路提交终验和两次保存。保留 T6 的已知非零反馈。逐路验证命令、反馈、开关、父退出、封存、RAM 与镜像身份及释放。三组无分歧、无封顶、无 OOM。原 PaTR 在首组空间报告差 4 KiB 时停止，TVCache 未执行，未用本批补齐正式分母。
- 首次私有构建因默认 Rust 版本与锁定配置不符，在制作头文件时停止，未派发工作负载。加载仓库的 IDAX_sandbox/scripts/env.sh 和 Rust 1.94.0 后，在仓外用 [clear_build.kernel](../../../../../evaluation/setup/clear_build.py) 重建。内核配置与安装件提取值相同，原 file_rq.ko 逐字节相同。只编译并加载一个额外的 [guest 观测模块](../../../../checkpoint/probes/copy_trace.c)，没有替换运行内核或原探针。构建、模块、图、结果和证据摘要见[回执表](rollout/receipts.csv)。

## 观测和核对

[诊断入口](../../../../checkpoint/rollout/diagnose.py)支持由[独立工程入口](../../../../checkpoint/rollout/copy_probe.py)显式传入观测器，常规入口和正式回放准入不变。工程批在冷根 VM 加载附加模块，立刻移除上传件。子 VM 继承只追加的元数据流，逐个核对父前缀、偏移、摘要、溢出和漏探。只跟踪任务盘普通文件、进程名 cp 的成功 ext4_file_splice_read、idax_cache_materialize、idax_cache_cow。原 file_rq 流独立记录缓存增删、写入、失效、清除及 IDAX 需求。

- [分片核对](../../scripts/sharing.py)在封存版本上核对路径祖先、文件大小、增量整页内容摘要、页偏移和源坐标。移除计数只在父冻结后与三个直接子分支命令前的共同前缀内按原页框确认，父恢复后的事件单列。清除按原探针的清除任务边界及页框确认。路径与版本在系统之间对齐，物理帧只在同组同一窗口比较。分片版本集合摘要为 `93e1acb48c3113aef45f4fae7f0ed13601ae5fcdc800883c66d6f92001c149aa`。
- 三个首工具全部进入后，独立观察线程按 200、500、850、1300、1900、2700、3700、5000、6500、8500 ms 触发，任一路反馈后结束。窗口名为预定触发点，不能据此比较速度。S、D、I 各尝试 9、9、10 次，各取得 9 个有效窗口。源映射三轮、普通 RAM 页表两轮，期间要求进度不变。只计窗口前已成功读完的整页，排除窗口内变化和复制开始后撤销、迁移或改写的页。D、I 首个全部读完的窗口分别为 cp1300 和 cp500，均在首工具内部，作为源范围对齐的工程诊断。
- [反馈窗口](rollout/stock.csv)使用[原复算器](../../../../checkpoint/rollout/pages.py)按四路反馈向量、完整读者集合对齐。S/D/I 各保留 13 次触发，成功 10/11/8，进度变化 3/2/4，另有 I 一次无有效捕获，各有两次挂起任务被更新触发替换。反馈前样本不纳入此表。缺测以空值或未知数保留。各窗口、读者子集、系统交集不累加。
- [正式成本复算](../../scripts/memory.py)核对原表和原始结果，按事件边界线性插值并做梯形积分。11 段覆盖整图，排除监视器前后时间。每段面积差拆为均值差乘平均时长、时长差乘平均占用，两项之和等于 D 或 S 减 I。组件均值用同一积分方法。峰值取 memory.peak，附上升前后的采样界限，不用插值估算页归属。

## 结果与取舍

[读取路径](rollout/paths.csv)与[物理窗口](rollout/windows.csv)证实 D 的两路补回、I 的逐页物化和共用源映射同时存在。D/I 在 76,871 个三路可比偏移上各冗余 600.55 MiB，直接清除子集 9,335 页也未见差额。普通反馈窗口最多验证脚本共用 12 KiB。工程批的 T9 交接数与正式批有显著差异，禁止移植绝对页数。原计时仅一轮，相对 D 峰值降低 4.60%，面积减少 2.23%，保存总耗时增加 30.50%。没有测得稳定收益，未证明峰值差的逐文件因果来源。

保留工程脚本和精简表，不改变系统默认值或原实验计划。只有能保证短读、管道持页、并发写、截断和隔离语义时才测试减少 splice 物化。若以峰值为目标，触发下一步的证据是后半程终验阶段的文件和匿名驻留差。未做新优化、正式重计时、额外模型采样、全量或历史回归。

## 复算与检查

仓内复核直接在仓库根运行。

~~~bash
evaluation/run.sh e2e verify c4
evaluation/run.sh test
evaluation/run.sh test c4
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider --import-mode=importlib \
  evaluation/test1-e2e/c4/tests evaluation/test1-e2e/tests/test_layout.py evaluation/checkpoint/tests/test_pages.py
~~~

入口冒烟 6 项、C4 相关 10 项、任务脚本及目录和页配对 36 项通过，范围有交叉。[仓内验证器](../../scripts/verify.py)检查两批表摘要、正式结果与独立诊断的绑定、分段加总、分支读取、物理帧和脚本页差额。

私有复算不启动 VM。以下从已清理批次恢复观测事件，需以首次解包的状态运行。工程原始回执仅供本地复核，禁止把事件、地址或命令原文导出到仓库。下列两个导出模块各执行两次，制备缓存退出后表内容仍逐字节一致。

~~~bash
M=/data/idax-c4-memory-ITKvs5XD
D=/data/idax-c4-system-gVrjN825
P=evaluation/test1-e2e/c4/batches
R=$(mktemp -d /data/idax-c4-recheck-XXXXXXXX)
sudo -n tar --zstd --keep-old-files -xf "$M/page-streams.tar.zst" -C "$M"
sudo -n unshare --net /usr/bin/python3 -EB -m evaluation.test1-e2e.c4.scripts.memory \
  "$D" "$P/40N9xYUg/rollout" "$R"
sudo -n unshare --net /usr/bin/python3 -EB -m evaluation.test1-e2e.c4.scripts.sharing "$M" "$R"
(cd "$R" && sha256sum -c "$OLDPWD/$P/ITKvs5XD/rollout/SHA256SUMS")
~~~

归档含 21 个分支事件文件，SHA-256 为 `fda211df229cbe8458f209eb0781aa3f06fe8eef3e715fbcac458c8b473fe036`。复算后先用 tar --compare 核对归档，确认没有在用进程，再按归档成员清理本次解包文件和临时导出。

本批运行时使用的工程命令如下，仅供核对实验顺序。需要另行制备新批，保留三图准入、同构建及模块登记。已签收的批次不会再次运行。

~~~bash
sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 /usr/bin/python3 -EBu \
  -m evaluation.checkpoint.rollout.copy_probe "$M/seed" "$M/c4-rollout-bpo-diag-$a" \
  "$a" "$M/frozen/c4-rollout-bpo.json"
~~~

## 清理

三个服务均确认退出、凭据移除、挂载和映射释放，无遗留 VM、快照句柄或源文件描述符。每组回执核验后在写锁内释放运行层。确认两套后备清单和 15 对内部硬链接无外部引用后移除 6 GiB 制备缓存，同时移除私有构建、附加模块、临时工具与导出。仅停止本批 registry 并撤销临时 ACL。事件流先比较归档和原文件、再逐个核对摘要后压缩保留。仓外私有证据约 466 MiB，批目录权限 0700。保留原正式数据、现有未提交工作和七份只读计划的原文。
