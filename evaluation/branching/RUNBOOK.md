# 四路搜索实验操作记录

本轮及后续复现只比较 PDF.js 和 Cython，每台 VM 使用 2 vCPU、8 GiB。主实验 [b16](results/b16/README.md) 和独立对照 [s16](../shale/results/s16/README.md) 各覆盖 6 张图、18 次有效回放。

从仓库根目录执行。阅读[实验定义](README.md)、[测试与字段](tests/README.md)和[独立 Shale 批次](../shale/README.md)。保留原始组，不从终验分数或性能反选轨迹。以下命令中的新批次只作为复现示例。已有结果可直接按第 4 节复核，无需访问模型或恢复镜像缓存。

## 1. 宿主、镜像与构建

使用支持 KVM 和 ublk 的实验宿主、已配置的本地 registry、仓库 Python 依赖和非交互 sudo。镜像和运行盘须同一挂载点，输出盘和运行盘都要维持 20 GiB 以上空闲。运行时服务会降权，工作目录的父目录需可穿过。私有命令、输出和模型回执保存在本地忽略的目录。只有 sample 与 sample_groups 会访问模型并产生费用。

```bash
export BRANCH_BATCH=repeat-$(date +%Y%m%d-%H%M%S)
run=evaluation/branching/run.sh
"$run" init "/data/idax-$BRANCH_BATCH"
"$run" prepare
"$run" prepare --check
```

A 读取 `IDAX_sandbox/build/fair/upstream` 的构建清单。S、C 读取 `IDAX_sandbox/build/hf-zero-pte/integrated` 的同一份清单，代码入口为[构建脚本](../ablation/setup/build_hf_zero.py)。[审计器](audit.py)锁定本次实测的 Firecracker SHA-256，并校验构建来源、镜像参数、二进制和独立转换的两份原生基底。prepare 复用历史预制入口，A-drop 只命中与 A 相同的缓存，正式计划只含 A、S、C。

## 2. 采样

默认供应商为 [EPCC](../workloads/profiles/v2/epcc.json)。从环境传入 EPCC_API_KEY，保留策略设置、实际供应商回执和脱敏的工具反馈。采样器读取密钥后从子进程环境移除。每个任务和策略的组号独立编号。历史指引仅在冷启动组内复用历史命令，每路须独立调用工具。BPO 预设第二轮结束分叉，三条子路从该点的对话和快照继续。多轮选型逐项执行[公开检查](profiles/stage_checks.json)，选择通过项最多的可继续路径，同分取编号最小者，最多八轮。

```bash
"$run" plan pdf bpo
"$run" sample pdf bpo 01
"$run" inspect pdf bpo 01
sudo -n --preserve-env=EPCC_API_KEY /usr/bin/python3 -B -m evaluation.branching.sample_groups \
  --batch "$BRANCH_BATCH" --jobs 3 pdf-tvcache-01 cython-tvcache-01 cython-bpo-01 pdf-beam-01 cython-beam-01
"$run" status
```

上面的并发入口只用于补采独立组。父进程保持宿主写锁和 KSM 配置，每个采样子进程验证继承的写锁，单独创建服务、cgroup、VM 和快照。每组有独立网络命名空间，服务只接通本机镜像仓库回环地址，供应商 HTTP 线程保留宿主网络。guest 始终离线。需要安静安装以减少临时日志等不可合并的早期命令时，可加上 BRANCH_QUIET_SETUP=1。此选项只影响 TVCache。补采时首路完成并退出后，其余三路并发冷启动。每路只可参考首路已经执行的前缀，离线编译时核对引用来源、时序和命令摘要。额外的[自然语言提示](../workloads/profiles/v2/setup_history.json)建议减少安装时的日志与时间信息。模型仍独立选择并实际执行命令。需要在 sudo 后生效时用 /usr/bin/env 传递。中断、缺切点或需要再采时保留原目录，下一次用新的数字组号。禁止将失败组内的单路拼到其他组。

## 3. 冻结、回放和复核

```bash
"$run" pack
"$run" preview
"$run" freeze
"$run" check
"$run" run --first --pack
"$run" run --pack
"$run" report
"$run" export
```

preview 核对原始回执和事件摘要，只预览入选情况。freeze 完成同一组核验并锁定选择。TVCache 由真实命令、反馈和 shell 状态自动离线编译，复核时重新编译再逐项比较。只统计模型工具中的使用，排除评分和终验。检查产物创建事件、读者的实际加载、使用命令、反馈和文件指纹，重建会中断版本继承。BPO 的读者只从并发子路计算。未证明至少两个读者的同题图保留作对照。选组后锁定 `selection.json` 和 `graphs.csv`。按两题各三种策略检查覆盖范围。b16 冻结时保留了旧任务占位，原始 missing 字段仍按当时的清单记录。追加采样后需要单独冻结新批次，不能替换已看过性能的图。

check 将配置、构建、各图身份、镜像、DAMON 参数及系统顺序写入 inputs.json。run 从首张合格 PDF.js 图开始串行运行，每图按 ASC、SCA、CAS 轮换。启动与保存后核查直接 I/O，冷启动和恢复分支核对实际回收参数。BPO 的主干与三子路不同时存活，允许重新创建设备，须逐次证明快照和有序 RAM 层摘要一致，同一波恢复仍须共用一个设备代次。每个切点保持 100 ms，模型等待为零。保存后的父路退出计时，每张图统计所有物理恢复。

run 默认复查并跳过已通过的前缀。出现系统故障时先核对原始失败回执和清理状态，再以 `run --retry-reason "具体原因"` 重试。report 不请求模型或启动 VM，重查各次回执、宿主时间序列、原始 RAM 层和清理情况，导出 metrics.csv、cuts.csv、pairs.csv、failures.csv 及 results.md。保留工作盘上的原始层，供日后复算显式 ZERO。补丁未通过测试保留在终验分母，系统故障不生成完整配对。

## 4. 归档与公开复算

[pack](setup/storage.py) 只处理服务清理已通过的回执。仅压缩本批次工作目录中单独持有的不可变层，跳过预制基底的共享硬链接。用 zstd 归档后，解压数据须逐字节通过原 SHA-256。可选的 --pack 在每次回放和审计完毕后执行，按压缩输出逐块检查 20 GiB 余量，每组三次结束后还会复查，归档时间不计入图内。report 对归档的 RAM 层在 /dev/shm 中逐层还原和重验，临时文件随读随清。手工复算时也可用 zstd -d -k 还原单个归档。

[export](analysis/export.py) 先复核私有回执，再复制摘要数据到 results 下的同名批次。graphs.csv 给出图与来源，sampling.csv 保留所有尝试及原因，artifacts.csv 用事件编号、命令 SHA-256、反馈摘要、退出码和产物 SHA-256 关联各路读者。candidates.csv 每行对应多轮选型中的一个实际候选，prefixes.csv 给出各路引用、匹配与实际共享的轮数。metrics.csv、pairs.csv、cuts.csv 分别给出绝对值、完整配对和物理切点。failures.csv 单列系统失败。完整命令及原始响应仅保存在私有批次。公开文件可在批次目录内执行 sha256sum --check SHA256SUMS 核对。

复算公开统计时，在仓库根目录执行以下命令。[复算脚本](analysis/totals.py)会重写批次目录的 `totals.csv`，并在终端输出逐图积分分解、首工具读量和逐次交接计数，不修改原始回执和配对数据。

~~~bash
(cd evaluation/branching/results/b16 && sha256sum --check SHA256SUMS)
/usr/bin/python3 -B -m evaluation.branching.analysis.totals evaluation/branching/results/b16
/usr/bin/python3 -B -m evaluation.shale.analysis.tools.compare --root evaluation/shale/results/s16
~~~

在实验机还可以只读核对 S/C 的最高采样时刻。脚本按图、系统、事件摘要和运行 ID 关联私有回执，打印 `memory.current` 最大样本、`file`、`anon` 和当时的事件编号。仅有公开 CSV 时跳过此步。

~~~bash
sudo -n /usr/bin/python3 -B -m evaluation.branching.analysis.totals evaluation/branching/results/b16 \
  --monitor-root evaluation/branching/.artifacts/b16
~~~

本机保留了原始采样记录、私有回执和正式回放的归档 RAM 层，可重新生成报告。已释放采样期间生成的一次性快照和独立对照使用的临时镜像副本。以下命令明确指定正式批次。

~~~bash
BRANCH_BATCH=b16 evaluation/branching/run.sh report
BRANCH_BATCH=b16 evaluation/branching/run.sh export
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run report --batch s16
~~~

## 5. 已完成批次的可逆缓存归档

[缓存归档器](setup/cache_archive.py)仅适用于本机 b16 的已核验清单。它核对原始设备号、inode、已退出运行实例和每个硬链接，只处理 PDF.js 和 Cython 的预制镜像载荷，排除 RAM 层。pack 按内容去重并完整解压验证。park 将可重建的镜像载荷移到隐藏名称，保留 inode 和链接关系，释放数据块。

归档期间，b16、s16 的 `report`、b16 的 `export` 和公开数据复算均可直接执行。新批次可按第 1 节使用新的工作根目录并单独准备镜像。若要复用本机这六份缓存，先执行 `restore`。restore 校验 SHA-256，恢复数据、时间和名称。不要在回放期间执行。

~~~bash
sudo -n /usr/bin/python3 -B -m evaluation.branching.setup.cache_archive restore
~~~

本次归档共 68 个文件、552 个路径、48 份去重数据，释放约 16.14 GiB。完整恢复时工作盘还需另外保留 20 GiB 可用空间。归档的索引和压缩数据位于本机私有目录 `.artifacts/b16/cache-archive/`。
