# 标准 KVM 的本地命令、启动与快照等待

2026-12-22 · [阶段验收](ACCEPTANCE.md) · [原同机结果](PARITY.md) · [等待分段及设计](BOTTLENECKS.md) · [执行计划](../OPTIMIZATION.md)

**保留显式 tuned 实验，不提升默认，不放大真实任务。** 同期五种文件图的合计耗时从 32.868 s 降到 22.603 s，缩短 31.2%，比 AgentENV 的 20.214 s 仍长 11.8%。增量保存中位数已接近 A。首路顺读、两种批量写和完整双路恢复仍有差距。右路随机读明显快于 A，却未守住同期旧组合。每种图每臂一次，以下结果仅说明这一批。

## 最终同图复测

每个输入按 A、combined、tuned 顺序各运行一次，各臂连续使用自己的已校验准备缓存。左右为同一保存点的两个后继，先并发恢复再依次读。读窗内计 4 MiB，三种读序先更新中部一页。写窗含 512 次 4 KiB 调用和一次 fsync。单位 ms。[逐项比较](tuning/comparison.csv)另列包含打开关闭的读窗及批量写后读回。所有图和原始值都在[逐次记录](tuning/measurements.csv)。

| 操作 | AgentENV | combined | tuned |
| --- | ---: | ---: | ---: |
| 顺序 pread 左 / 右 | 9.819 / 13.040 | 13.164 / 8.981 | 11.530 / 3.453 |
| 顺序 mmap 左 / 右 | 9.654 / 6.050 | 7.910 / 5.512 | 7.677 / 1.629 |
| 打乱 pread 左 / 右 | 63.955 / 64.055 | 29.682 / 3.856 | 27.323 / 5.214 |
| 连续覆盖含同步 | 10.355 | 17.820 | 16.043 |
| 乱序覆盖含同步 | 9.611 | 13.104 | 13.879 |

右路顺读、映射、打乱均低于跨启动 K 的历史中位 3.640、3.688、7.296 ms，但 tuned 的筛选右路打乱为 15.154 ms，超过 K。最终样本右路打乱比同期旧组合多 1.358 ms，增加 35.2%。两组 guest 与文件策略相同，实际来源记录从 213 条变成 3 条，碎片数量不足以解释方向。批量写后左路读回相对 combined 也慢了 32.4% 和 42.4%。不能认定随机读已无回退。

连续和乱序写的 pwrite 部分在 tuned 分别为 9.750、8.520 ms，A 为 4.297、4.173 ms。fsync 分别为 6.272、5.323 ms 和 5.885、5.416 ms。差额主要落在写调用内。乱序写合计仍比旧组合高 5.9%。未改 guest 写路径，未预触输入缓冲区，不能分辨首次触页、普通 folio、版本与写回跟踪各自的占比。

### C/R、等待和成本

[汇总表](tuning/summary.csv)按臂及分支分别取五种图的中位数。保存用 create，完整 FORK 包含就绪后检查。双路跨度从两请求先发到最后返回，只计算一次重叠时间。各行独立取中位，不能直接相加。

| 阶段或成本 | AgentENV | combined | tuned |
| --- | ---: | ---: | ---: |
| START，ms | 1,018.07 | 2,497.76 | 1,533.49 |
| 首次保存，ms | 1,124.48 | 672.11 | 624.79 |
| 首保存结束到首次退出开始，ms | 47.42 | 638.04 | 52.41 |
| 写者 FORK，ms | 217.85 | 166.94 | 167.43 |
| 增量保存，ms | 96.41 | 129.19 | 97.65 |
| 左 / 右可执行，ms | 175.25 / 174.59 | 161.29 / 160.42 | 157.46 / 156.76 |
| 左 / 右完整返回，ms | 189.26 / 197.64 | 180.16 / 183.64 | 191.26 / 207.66 |
| 双路跨度，ms | 198.45 | 191.24 | 208.57 |
| 宿主 CPU 秒 | 3.378 | 4.087 | 3.863 |
| 峰值 MiB | 810.38 | 734.43 | 739.05 |
| 宿主读 / 写 MiB | 139.74 / 373.91 | 115.27 / 336.69 | 115.27 / 336.06 |
| GiB·s | 1.947 | 3.069 | 1.591 |

- [启动采样](tuning/boot.csv)中，首次观测到冷 VMM 至请求完成的时间中位从约 1,363 降至 923 ms。启动请求内相邻两次非零 ticks 不变的采样对从每图 3–4 对变为 0。采样周期约 100 ms，首次观测时间有误差。启动准备从 932 降至 424 ms。对 A 仍有约 554 ms 的启动请求差距。tuned 的顺读图在首次观察到 VMM 时已过 1.416 s，不能把这段时间都算到 guest。
- [保存明细](tuning/saves.csv)里，tuned 最终 10 次都复用了本次新文件的回读摘要。增量串行重算从 34.67 ms 到 0，发布从 41.07 到 6.61 ms，导出内回读尾等 0.84 ms。增量 create 比旧组低 24.4%，比 A 高 1.3%。首次导出从 190 增到 415 ms，文件同步从 38 增到 74 ms，在原 285 ms 串行重算消失后，首次 create 净降约 47 ms。不能将消除的重算全记为收益。
- [派生明细](tuning/forks.csv)里，右路可执行后仍花 41.77 ms，旧组 28.49 ms，A 13.06 ms。两路完整返回相对旧组合分别慢 6.2% 和 13.1%。右路及双路跨度相对 A 各慢约 5.1%，未过 5% 线。计时覆盖服务网络确认、设备归属、RAM 设备与磁盘代次、DAX 和驻留核验。独立调用诊断中，原组合双路各自 RAM 核验约 7 ms，DAX 约 12–15 ms。两路在事件循环中有串行部分。这个诊断早于元数据优化，不能从新读数直接扣除。
- [互斥分段](tuning/intervals.csv)逐纳秒闭合。对旧组合，五图冷启动请求少 1.48 s、准备少 2.62 s、建文件少 1.64 s、首保存后间隙少 1.38 s、写者和读者在读写窗外的其余操作合计少 1.74 s。对 A，启动请求和首保存后间隙仍多 3.86 s 和 1.85 s。首保存后间隙的 2.061 s 中，单个顺读图占 1.852 s，该图全程 7.161 s，旧组 7.050 s。A 也有一次写者恢复长达 1.908 s。样本顺序和宿主负载有影响，不剔除慢样本，不用跨输入中位数代替合计。

## 条件和判据

本轮优先消除重复初始化、无效等待和可重叠的串行工作。保留 guest 文件版本、每台 VM 单独建立的二级映射、根盘 FLUSH、父退出与完整快照确认。先验证单项，再筛选组合。按上次同机小样的口径，读写与 C/R 各项时间不超过 A 的 105% 才考虑扩大实验，同时核查对上一组合的回退。原计划对定制 K 的七项判据不变。筛选样例每种输入每臂一次，不能判定三轮达标，也不把各候选最好的一次拼成结果。

同机同启动的标准宿主 `6.19.9+`，无私有接口，保持 128 KiB 恢复预算。固定 NUMA 0、原 CPU 集合、每 VM 2 vCPU 和 8 GiB，整组 30.5 GiB、禁 swap，Django 镜像、[文件夹具](../../../evaluation/file_io/README.md)及各输入的图摘要一致。独立目录准备，开始时后备驻留为零，录制等待为零。正式计时不装观察模块，不回收、不额外预热、不开写计数。A 为 `002da4204b68`，使用 Unsafe，持久刷新保证未知。旧组合 `6b9fe8a15bf6` 和 tuned `267af61196f8` 均使用 Writeback，核对 FLUSH。两种 IDAX 仅 RAM 快照下层显式 buffered，根盘后端保持直接 I/O。只保证同机恢复。

## 逐项验证

- **本地命令**。[local](../../../IDAX_sandbox/src/agentenv-standard/local.patch) 仅对禁用重定向的 IPv4 回环 HTTP 客户端选择已经编入的 rustls 后端，省去为明文调用反复加载本机证书库。HTTPS 和其他来源保留原配置。回环桩在查询已运行实例后收到 Start 即按预期拒绝，不创建 VM。四轮两次请求间隔，原版 70.18–71.81 ms，A 9.11–9.29 ms，local 8.65–9.51 ms。独立 [VM 验证](tuning/components.csv) 的 uname 和 mkdir 为 31.77、25.94 ms，未换 CLI 的 keyboard 为 95.23、89.06 ms。
- **引导握手**。[keyboard](../../../IDAX_sandbox/src/firecracker-standard/keyboard.patch) 仅在 IDAX 冷启动的第一条键盘命令为 GETID 时补齐 ACK 后的两字节标识。控制器参数、后续命令及恢复沿用原行为。启动请求内相邻 VMM 非零 CPU 计数相同的采样对在 local 为 3，在 keyboard 为 0。两次启动请求分别为 1.956、1.915 s，不能把采样空闲时间直接当成节省量。
- **RAM 发布**。[publish](../../../IDAX_sandbox/src/agentenv-standard/physical.rs) 仅对当前导出独占、初始为空、单链接的 Raw 临时文件生效。写成功后排入最多 512 条区间通知，独立线程按物理偏移归并，最多保留 128 段空隙，按 128 KiB 连续回读，尾部单独处理。导出与回读并行，不改变写入次序要求。缺口、重叠、读取失败、版本或大小不符时，丢弃结果并按原路径重算。保留发布同步、身份核对和退出后全量复读。三次保存共复用 400,506,880 B。验证依赖未发布文件无其他写者，不支持任意外部并发改写。单独开回读补测导出失败，确认线程启动、临时文件删除、未改名、原文件未变。
- **核验执行器**。[DAX 元数据核验](../../../evaluation/workloads/runner/vm/dax_evidence.py) 用 Linux O_PATH 固定对象，通过 proc 读取路径并用 fstat 与路径再次比对，减少重复解析父目录。保留文件类型、权限、大小、位置和绑定核验。合成路径五组各 100 次的每对检查中位从 94.29 降至 37.98 微秒。这是执行器开销，适用于本批全部 DAX 组。旧组合在新执行器上重跑，A 无该类核验。

## 未纳入的两项实验

[筛选明细](tuning/measurements.csv) 中 `screen-` 各两种图，顺读和打乱读各一次。按输入交替执行四组。下表读窗均为毫秒，左路先读，右路在 IDAX 目标 1,024 页已驻留后从另一台 VM 读取。单页更新，文件 4 MiB。

| 组 | 顺序左 / 右 | 打乱左 / 右 | 两图平均宿主读量 MiB |
| --- | ---: | ---: | ---: |
| combined | 11.97 / 3.21 | 27.42 / 7.46 | 115.93 |
| window | 11.20 / 2.78 | 27.85 / 16.35 | 117.05 |
| tuned | 10.67 / 2.71 | 27.99 / 15.15 | 117.80 |
| base | 11.40 / 3.21 | 27.75 / 14.58 | 137.12 |

- [window](../../../idaxfs/linux/idax/standard-kvm/window.patch) 在已认可的连续范围内最多复用 16 页的 guest 来源描述。代次、脏范围、前一页、映射与 2 MiB 边界均须满足，逐页按需安装。[独立诊断](tuning/diagnostics.csv) 的顺读出口累计各命中 758 次，映射、打乱、保持映射均为零。右路打乱读比原组慢，沿用原 guest 的 tuned 和 base 同样出现慢值。实际来源分段数及调度有波动，未证明由窗口触发，也没有足够证据排除回退。未覆盖并发 GUP 压力，暂不组合。
- [base](../../../IDAX_sandbox/src/firecracker-standard/base.patch) 在 keyboard 上仅对首代整文件绑定的只读根盘基底恢复普通按需预读，增量层、局部和复用槽保留 MADV_RANDOM。以根盘 lower 的设备与 inode 对齐首次保存的绑定 0，确认是 3,330,510,848 B 的 base.data。[采样](tuning/stalls.csv) 中首次快照结束至 RETIRE 起点，local 596 ms，34 次双 vCPU 采样内 31 次处于 folio_wait_bit_common，主缺页增量 144。base 为 148 ms，9 次采样内两项均为零。两组还改变了 CLI、引导和交接页数，不把全部差额归给预读。
- [同交接页数的 gate](tuning/mechanisms.csv) 中 tuned 与 base 都交接 176 个基底页和 209 个增量页。间隙从 763 降到 287 ms，读请求从 6,476 降到 3,905，整轮读量多 20.71 MiB，首次保存附近的文件缓存多约 21 MiB。计时两图平均读量相对 combined 增加 18.3%，且 base 的顺读图 START 为 11.70 s。保留全部慢值。打乱读访问的是增量文件，无法覆盖基底自身的随机读放大。

## 保留与停止条件

保留 local、keyboard、publish 及其精确组合 tuned 供复核。两项未组合的安装仅作反例。宿主回退用新目录 `evaluation/run.sh init NEW_BATCH --host-source off`，不改变常规 C 的要求。未切换宿主内核、修改持久启动或引入新内核接口。

本轮能直接定位的重复开销已显著减小。增量 RAM 回读尾等不足 1 ms，同步约 3.5 ms，空闲报告约 0.7 ms。即使消除相对旧组合的双路恢复净增加，五图也只省约 71 ms，占 0.3%。为此跳过确认或缓存跨阶段身份会削弱核验。现有较大余量集中在冷启动 CPU 工作、保存后首次碰到冷文件页及写者首次触页。这里没有证明实现已经达到下限。

若能把慢启动稳定分到 VMM 启动前或 guest 的具体初始化函数，再针对那一步优化。若基底缺页在相同交接量下反复出现，先按 inode 核对必要页和无效读取，再考虑更窄的提示。写路径下一次值得改变方案的证据，是不改变写命令时能把额外 4–5 ms 分到可省的重复工作。跳读和写入未通过前，不提高预取预算，不删除 FLUSH，不再扩大采样或进入多任务 rollout。

## 实验与复算

本批共 16 个独立目录，三次单项 gate、三次定向诊断、三对 gate 和 ept-held、八次筛选计时及十五次最终计时，共 35 个完成单元。独立门槛见[调用审计](tuning/ioctls.csv)与[共享重读](tuning/diagnostics.csv)，外部私有调用和丢失为零。保持映射重读仍按需进入 EPT。计时包括两个保存点、先退出的父代、后继隔离、RAM 标记、写后哈希和全部退出。每次派生分别列[请求、重连、可执行与后续核验](tuning/forks.csv)。成本用整个图的 elapsed，不把并发分支时间相加。

首次在普通用户的私有目录准备时服务归属检查缺少 ublk daemon，未形成有效 VM 样本。保存失败和清理回执，在 root 建立的独立 0700 批次重做。window 首次构建因内核配置漂移中止，载入仓库构建环境后重建并通过逐字节配置检查。构建日志中有未使用导入等警告。未改变三份原计划或历史成绩。

复现使用同一启动和原机的[前置安装](../../../evaluation/setup/README.md#同机读写与保存恢复)。先核对输入，再从仓库根执行。构建目录已存在时保留，首次构建只执行缺少的模块。单项诊断和筛选不属于最终统计，实跑期间不可改动脚本。脚本会校验 K 锁、当前启动与能力、镜像、夹具、构建和开关，并拒绝复用成本目录。

~~~bash
set -eo pipefail
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/{standard-kvm,unpatched-host,shale-comparison}/tests evaluation/workloads/tests --ignore=evaluation/workloads/tests/test_entrypoint.py
source IDAX_sandbox/scripts/env.sh
for part in local keyboard publish tuned window base; do
    if [[ ! -d "IDAX_sandbox/build/standard-kvm-$part/integrated" ]]; then
        /usr/bin/python3 -EB -m "evaluation.setup.${part}_build"
    fi
done
K=/data/idax-standard-kvm-IHCqR5Uo
V=$(sudo -n mktemp -d /data/idax-tune-XXXXXXXX)
sudo -n mkdir "$V"/{meta,lock}
sudo -n cp /data/idax-standard-after-FmJcydC0/host.json "$V/"
sudo -n cp "$K"/lock/{fixture,file_rq.ko} "$V/lock/"
function run_tuning_stage() {
    local step="$1"
    shift
    sudo -n /usr/bin/python3 -Bu -m "improvements.standard-kvm.scripts.$step" "$V" "$K" "$@"
}
run_tuning_stage tune local keyboard publish
run_tuning_stage stalls local-buffered lag
run_tuning_stage observe tuned-buffered window-buffered base-buffered
run_tuning_stage stalls base-buffered baseLag
run_tuning_stage tune_cost screen combined-buffered,window-buffered,tuned-buffered,base-buffered pread shuffle
run_tuning_stage tune_cost final A,combined-buffered,tuned-buffered
~~~

下列复算针对归档批次，另包含一次定位调用的 pr-C 以及本地 [HTTP 与元数据小样](tuning/micro.csv)。独立探针和记录放在批次的 `meta/diagnostics`。旧版脚本存于 `lock/parity.tar.gz`，单项和门槛执行器见 `lock/component.tar.gz`、`lock/extra.tar.gz`。旧版清单应在解出的独立目录校验，不能用它覆盖当前工作树。

~~~bash
set -eo pipefail
R=improvements/standard-kvm/results
V=/data/idax-tune-CL6MAGfn
out=$(mktemp -d)
sudo -n bash -ec 'cd "$1"; sha256sum --quiet -c meta/receipts.sha256' _ "$V"
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.tuning.recompute "$V" "$out/recheck"
sudo -n diff -rq --exclude='*.py' "$out/recheck" "$R/tuning"
sha256sum --quiet -c "$R/TUNING.sha256"
mkdir "$out/old"
sudo -n cat "$V/lock/parity.tar.gz" | tar xzf - -C "$out/old"
(cd "$out/old" && sha256sum --quiet -c "$R/PARITY.sha256")
sudo -n rm -r -- "$out/recheck"
rm -r -- "$out/old"
rmdir "$out"
~~~

## 检查与清理

- `evaluation/run.sh test` 通过 15 项，`check` 通过 5 张图与 4 个片段。阶段及工作负载相关测试通过 140 项，包含 5 项窗口验证。构建分别通过 CLI 8 项、keyboard VMM 30 项、base VMM 32 项、server 38 项过滤测试，范围有交叉。另在回读开启时复核 1 项失败清理。上一批同机结果与等待分段重算逐字节一致，旧版源摘要在独立解包路径校验。
- 35 份完成回执和 16 份准备回执均已核对。无强制停止、残留 VM、快照句柄、挂载、映射、打开文件、ublk、控制组或追踪实例。已清理本批运行层、准备缓存、重复夹具、临时源码、构建目录和复算导出。旧批次、全局缓存和现有构建未覆盖。忽略目录中保留六份独立安装共约 2.2 GiB，原机私有回执约 33 MiB。回执索引含 902 项，SHA-256 为 `5ed0d4ede4f7e29fe1c7fe3ae16d846d7f5bcb181fe65927a1eb6bba560d22d6`。当前代码与表见[本轮摘要](TUNING.sha256)。
