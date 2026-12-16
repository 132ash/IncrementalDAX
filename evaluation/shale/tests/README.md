# Shale 四路搜索对照测试

实验和复现只比较 PDF.js 和 Cython。正式批次 [s16](../results/s16/README.md) 独立完成 6 张冻结图、18 次有效回放，另保留一次失败记录。对同一张冻结图，在本批次内分别运行 **IDAX、Shale-Seal、Shale-blk**。只读导入[主实验](../../branching/README.md)在查看性能前选定的任务、输入和图摘要，三方使用同一份命令与选路记录。

## 1. 固定三种策略

| 策略 | 四路时序 | 重点观察 |
| --- | --- | --- |
| TVCache | 按公共前缀树保存，旧父退出，父路和子路同点并发恢复，合计四个叶子 | PDF.js 安装后多路加载依赖的首个工具耗时、峰值和内存积分 |
| BPO | 旧父退出后先同点恢复主干，终验回收后再从原快照并发恢复三路 | 主干对文件的修改是否与三个后继隔离，后继读入原版本时的内存和耗时 |
| 多轮选型 | 首轮四路冷启，按冻结的四选一结果保存胜者并退出，下一轮同点恢复四路，最多八轮 | Cython 扩展局部重建、再次保存和下一代读取的累计成本 |

## 2. 逐图核验并计时

1. 同宿主、同基底内容与持久化要求。两题每台 VM 统一分配 2 vCPU、8 GiB。三组开启 DAMON、页报告，关闭 KSM，按主实验的零驻留与等待规则运行。可比的根盘块 I/O 开启并核验 Direct I/O。FS-DAX 映射访问单列，文件描述符的 `O_DIRECT` 检查对该访问方式不适用。记录实际可用配置和差异。
2. 在首张配对图中核对保存点、父 VM 退出、恢复来源、各路私有写层、产物版本和终验。主干后续修改对兄弟不可见。记录选路、实际并发度和物理恢复次数。按[接入清单](../src/README.md)注明完整实现或原型及缺失能力。
3. 记录整图宿主 cgroup 峰值、GiB·s、墙钟、总 I/O 和任务结果。将预置进程及后台复制纳入资源统计。按相同工具边界列出构建或写入、保存停顿、旧 VM 退出、恢复至首个工具完成的时间。以实测墙钟判断总成本，重叠执行的阶段分别展示。

每组原始回执分别放入 `../.artifacts/<批次>/{idax,shale-seal,shale-blk}/`，配置、逐图结果和结论写入 `../results/<批次>/`。分别给出 IDAX 相对两组的绝对差值和节省率。

## 3. 判断 IDAX 是否有独特优势

| 同图结果 | 能支持的判断 |
| --- | --- |
| IDAX 比 blk 省内存，与 Seal 接近 | 支持直接映射文件的共同收益。跨代复用也是 Seal 的能力 |
| 相对 Seal，IDAX 在已有文件更新阶段更快，节省覆盖了保存和恢复代价，整图内存相当或更低 | 该类负载支持缓冲写与跨代映射组合的优势。结合实际覆盖写证据说明适用场景 |
| IDAX 只缩短写入阶段，整图时间持平或增加 | 分列冻结、写回、交接与 RAM 导出成本，报告写入收益被抵消的阶段 |
| 主要生成新文件或反复重建，Seal 领先 | 按实际文件生命周期报告结果，说明逻辑零区直接写入及减少 guest 同步的适用场景 |

## 4. 从仓库根目录执行

### 复核已有结果

即使 b16 的镜像缓存已归档，仍可从本机原始回执生成 s16 报告。第二条命令只需公开数据，详见[汇总说明](../analysis/README.md)。

~~~bash
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run report --batch s16
/usr/bin/python3 -B -m evaluation.shale.analysis.tools.compare --root evaluation/shale/results/s16
~~~

### 准备新批次

需要已有的 IDAX 锁定构建、依赖缓存、上游 Git 树、静态 BusyBox、cpio、gcc、KVM 组权限及可用的 cgroup v2。以普通用户构建和运行 guest 探针。读取受保护的 prepared-cache、验证专用 cgroup、运行独立批次需要通过 sudo 启动。以下示例中的批次目录应是新的。使用 b16 的预制镜像做产物检查或新回放前，请先按[缓存归档说明](../../branching/RUNBOOK.md#5-已完成批次的可逆缓存归档)恢复原缓存。也可在新的主实验工作根目录中单独准备镜像和冻结图，再将源目录和缓存路径改为对应的新位置。

```bash
/usr/bin/python3 -B -m evaluation.shale.src.build
/usr/bin/python3 -B -m unittest -v evaluation.shale.tests.test_layers
/usr/bin/python3 -B -m evaluation.shale.tests.preflight --target evaluation/branching/.artifacts/b16/target.json
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.check_monitor
/usr/bin/python3 -B -m evaluation.shale.tests.smoke --batch kvm-test
```

`smoke` 开始前检查 KSM 已关闭，命令本身不会切换宿主参数。每条路径都在小型 ext4 上验证原文件、新文件、共享映射写、三路隔离、二次封层和第三代读取。用 `check_monitor` 单独测试普通用户入组、临时文件冷启动门槛、100 ms 采样和资源清理，不启动 VMM。

### 独立产物检查

以下步骤只验证正确性。临时目录使用内存盘，避免改写或硬链接原镜像。输入清单与 guest 脚本来自对应任务的真实准备阶段，随后插入一次仅供诊断的 `fsync` 与 FIEMAP。原始回执保留到 `.artifacts/`。临时路径中可能有很大的稀疏文件，确认归档后可删除本次建立的目录。

```bash
set -e
A=evaluation/shale/.artifacts
D=$(mktemp -d /dev/shm/shale.XXXXXXXX)
for task in pdf cython
do
  sudo -n /usr/bin/python3 -B -m evaluation.shale.src.image \
      --cache /data/idax-branch-b16/prepared-caches --task "$task" --output "$D/$task"
  for mode in shale-seal shale-blk
  do
    /usr/bin/python3 -B -m evaluation.shale.tests.workload --task "$task" --mode "$mode" \
        --image "$D/$task" --out "$D/$task-$mode" --archive "$A/extents-test/$mode/$task"
  done
done
/usr/bin/python3 -B -m evaluation.shale.tests.evidence --kvm "$A/kvm-test" \
    --extents "$A/extents-test" --out evaluation/shale/results/probes-test
```

### 整图正确性预演

可先运行单张已经封存的图。将 `campaign.json` 和同目录的 `events.jsonl` 只读复制到普通用户可见的私有临时目录。预演使用正式调度器、实际命令、公开评分和原终验，跳过宿主资源对照。以下示例接上面的 `A`、`D` 两个变量。

```bash
graph=evaluation/branching/.artifacts/b16/sampling/mozilla__pdf.js-20957/pdf-bpo-01/frozen
mkdir "$D/graph"
for item in campaign.json events.jsonl
do
  sudo -n cat "$graph/$item" > "$D/graph/$item"
done
for mode in shale-seal shale-blk
do
  /usr/bin/python3 -B -m evaluation.shale.src.worker --mode "$mode" --image "$D/pdf" \
      --campaign "$D/graph/campaign.json" --out "$D/bpo-$mode" --archive "$A/bpo-test/$mode"
done
/usr/bin/python3 -B -m evaluation.shale.tests.evidence --kvm "$A/kvm-test" \
    --extents "$A/extents-test" --graph "$D/graph/campaign.json" "$A/bpo-test" \
    --out evaluation/shale/results/probes-test
```

### 独立性能批次

准备好主批次的 `selection.json`、`graphs.csv`、`target.json`、采样回执和编译好的 TVCache 图后，再进入以下步骤。运行器只读取主批次，校验主实验构建摘要与原始任务。每次测量期间使用 ASB 的独占写锁和可恢复的 KSM 配置。不会全局清理页缓存。原型的宿主进程和所有 VMM 在专用 cgroup 内运行，启动前逐文件用 mincore 检查镜像、索引、内核和 initramfs 零驻留。IDAX 复用主实验的冷启动检查。三条路径的运行盘和缓存必须位于相同的块设备挂载点，保持至少 20 GiB 空余空间。原型的正式运行器拒绝 tmpfs。

```bash
batch=repeat-$(date +%Y%m%d-%H%M%S)
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run check --batch "$batch"
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run run --batch "$batch" --first
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run run --batch "$batch"
sudo -n /usr/bin/python3 -B -m evaluation.shale.tests.run report --batch "$batch"
```

默认源目录是 `evaluation/branching/.artifacts/b16`，用 `--source` 指向另一冻结批次。可用 `--scenario pdf-bpo` 限定一张图。存储默认使用 `/data/idax-shale-<批次>`，运行根目录由入口创建。中断或失败须保留回执，重试要用 `--retry-reason` 说明原因。已通过的测量会在复用前重审。每图沿用冻结顺序的三个位置，把 A 换成本地 blk、S 换成本地 Seal、C 仍为独立运行的 IDAX。禁止把正确性回执或主批次性能拼入对照。

`metrics.csv` 包含 cgroup 峰值、积分、I/O 和实际终验。只有三方均通过审计且选路相同时才进入 `pairs.csv`，节省量为对照值减去 IDAX 值，节省率为一减去 IDAX 值与对照值之比。另标出公共反馈与终验是否相同。原型沿用 Replay 的严格终验复核，终验退出码与采样不一致时保留失败回执。原型 guest 无 AgentENV 服务，控制面和后台复制均在原型 cgroup 内。IDAX 的宿主控制程序在服务 cgroup 外，进程组成有差异。

`cuts.csv` 按物理恢复分行，多个后继的写入、保存、退出可能来自同一次执行。写入时间对应冻结证据的生成命令，未发现该命令时留空。原型的 `save_ns` 包含已恢复 VM 的 RAM 起始文件复制、预复制和暂停，`remaining_ms` 包含暂停请求余下工作与文件同步。退出时间包含封层索引生成。IDAX 记录创建、冻结、写回字节、封层、交接以及 RAM 层文件大小。两者都保留额外 100 ms。原型 `ram_bytes` 取自稀疏 RAM 文件已分配空间，IDAX 取最新一层文件长度，两项口径不同。还原后无模型工具的 VM 留空，不把终验当首个工具。

独立批次会按运行释放大文件。C 完成后先审计服务退出和清理状态，按主实验 `cut_rows` 提取 RAM 层散列、正文页数、显式 ZERO 与逐切点明细写入 `idax-cuts.json`。回读通过后，仅在独立批次的无挂载、无进程且名称符合运行 ID 的子目录中清理暂存文件。两个原型各在恢复依赖解除时释放 RAM，最后一个后继退出后删除一次性层，复核 `evidence/result.json` 与原回执相同后清理临时目录。每题两个原型共用一份只读稀疏基底，下一次回放仍重新验证零驻留。停止异常时保留诊断现场，禁止自动删除原始准备缓存。
