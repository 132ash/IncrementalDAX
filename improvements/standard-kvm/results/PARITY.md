# 标准 KVM 与 AgentENV 的同机小样对照

2026-12-22 · [阶段验收](ACCEPTANCE.md) · [原执行计划](../OPTIMIZATION.md) · [上批追加实验](NEXT.md)

**组合版保留为实验安装，未进入新的真实任务 rollout。** 首路顺序读和打乱读有改善，右路顺序读没保住原收益。批量写、增量保存和两个后继的完整恢复仍慢。常规集成默认不变，裸机回到 `evaluation/run.sh init NEW_BATCH --host-source off` 的 B。下面先列同版本完整结果，不用各变体最低值拼表。

## 最终同图复测

在同一启动下对比 A、`--standard-combined buffered`、O。每种输入各一次，O 只复核顺序与打乱。表内为 ms，读数依次为第一个后继和第二个后继，两次都读满 4 MiB。三种读法先由写者在中部改一页。另两种写法各覆盖中间 2 MiB，表内是含 fsync 的总时间。详见[逐项配对](parity/matched.csv)。

| 操作 | AgentENV A | IDAX 组合版 | 同期 O |
| --- | ---: | ---: | ---: |
| 顺序 pread | 9.329 / 6.766 | 6.028 / 8.625 | 25.017 / 4.458 |
| 顺序 mmap | 7.707 / 8.396 | 11.086 / 1.770 | 未测 |
| 打乱 pread | 73.250 / 89.636 | 27.473 / 4.079 | 29.306 / 16.397 |
| 连续 512 次写 | 11.476 | 15.067 | 未测 |
| 乱序 512 次写 | 10.294 | 17.433 | 未测 |

- 首路顺读比 A 快 35.4%，右路慢 27.5%，且比 O 慢 93.5% 左右。两路打乱读均无顺序快捷路径，比 A 低 62.5% 和 95.4%。不同轮次的文件分段和单页耗时相差较大，不推断稳定提升。K 旧右路顺序、映射、打乱中位分别为 3.640、3.688、7.296 ms，跨启动参照下顺读仍未达标。
- 组合版连续写的 pwrite / fsync 为 8.470 / 6.384 ms，A 为 4.786 / 6.666 ms。随机写分别为 9.310 / 8.086 ms 和 3.964 / 6.178 ms。主要差距出现在写调用内。未启用写计数，不能把差额直接归给 COW 或目录。三种单页改写含同步均低于这次的 A。

五个相同文件图各有两次保存、一次单路和两次并发恢复。下表按分支分别取五次中位数，单位 ms。不同指标独立取中位，不保证可加。完整明细见[保存](parity/saves.csv)、[恢复](parity/forks.csv)和[成本](parity/summary.csv)。

| 操作 | AgentENV A | IDAX 组合版 | 说明 |
| --- | ---: | ---: | --- |
| 首次保存 | 1,186.110 | 619.588 | 组合版低 47.8% |
| 写后增量保存 | 104.700 | 133.155 | 组合版高 27.2%，五次区间 123.982–136.417，A 为 95.835–107.977 |
| 写者完整恢复 | 586.900 | 163.220 | A 在 157.862–1,689.282 间波动，三轮基线中位仅 166.324 |
| 左右 shell 就绪 | 152.624 / 152.000 | 150.730 / 150.253 | 含恢复请求和重连 |
| 左右完整 FORK | 165.305 / 172.906 | 184.115 / 197.328 | 高 11.4% / 14.1% |
| 左右就绪到核验结束 | 14.328 / 19.685 | 34.680 / 51.333 | 记录额外等待，保留全部核验 |

五图合计为 A 22.169 s、组合版 31.672 s。**此处是文件微测全流程，不能解释成 agent 吞吐量。** 单图中位 4.593 / 6.236 s，冷启动中位 1.120 / 2.550 s。合计宿主 CPU 18.773 / 20.311 s，最高内存 829.3 / 754.2 MiB，单图内存时间中位 2.150 / 2.883 GiB·s。组合版峰值较小，但长耗时增加了内存时间。各图 cgroup 读写量中位分别为 A 137.9 / 375.3 MiB、组合版 120.4 / 337.3 MiB。

组合版写后空闲报告中位 0.699 ms，扫描 9.688 ms，对照最初 sequential 为 130.942 和 79.134 ms。写后保存从 334.618 降至 133.155 ms，前后是相同五种负载、不同轮数的筛选，不能将全部变化归给单项。剩余准备 40.615 ms（冻结 25.598 ms）、RAM 导出 26.704 ms、重新计算 RAM 摘要 34.492 ms。上游的持久化边界不同，未放松写回、内容复核或提交确认。

## 判据和口径

目标是在原宿主保留顺序读收益，避免随机回归，同时降低写入、保存与恢复等待。先在小负载与 A 对照，未通过就停在小样。用户没有指定“相当”的数值范围，本批沿用 5% 成本容差，分别检查两路读窗与含打开关闭总时长、写入含 fsync、首次与增量 create、每个完整 FORK。另与 O 比顺序和乱序，保留原计划对定制内核 K 的读窗 ≤ K、总时长 ≤ 1.05 K 要求。单次筛选不能宣布稳定达标。所有结果都用原始纳秒，区间内不剔除慢值。

- 宿主 `6.19.9+`，相同启动、NUMA 0，物理核 8、10 至 54 的偶数核，schedutil，30.5 GiB 无 swap。每 VM 2 vCPU、8 GiB，KSM 未参与，DAMON 与 free page reporting 开启。相同 django 输入与镜像、零录制等待、预备镜像核验、运行层初始驻留为零，无额外预热、同步或 VM 内等待。
- [A](../../../evaluation/workloads/runner/backends.py) 是历史 opt18 的 AgentENV 上游安装 `002da4204b68`，guest `6.18.0-agentenv-nestedvirt`。IDAX 为 `6.19.9-idax-asb-guest`。两边根盘 direct 开关一致，A 使用 Unsafe，持久化能力未知，IDAX 用 Writeback 并检查 FLUSH。比较实际配置和完整调用，只承诺 IDAX 同机恢复，不推断断电等价。根盘预读配置分别为 8,192 和 128 KiB，未改成单一配置。
- [文件图](../../../evaluation/file_io/README.md#同机读写对照)每次冷建 4 MiB 文件，落盘并按原夹具释放初始文件缓存。恢复写者，原位写 1 页或中间 2 MiB，再保存并退出。两个后继并存，先左后右，首轮读满 1,024 页。验证三段内容、RAM 标记、私有可写盘、父退出、同代 RAM 和兄弟隔离。IDAX 右路开始前 1,024 页全驻留，左路初态逐次记录。A 没有同样的来源坐标，不强制命中缓存。批量写后的顺读为内容验证，不能替代三种读测试。
- 保存是 SNAPSHOT.create，另外保留含观测的事件时间。FORK 从发起到 shell 就绪且完成设备、代次和映射核验，包含并发下的等待。rest 是完整 FORK 减 shell 就绪，含调度和核验，不能算成 KVM 预填。运行时间包含冷启动与各自的观测工作，A/C 观测量不同，不能当成工具调用耗时。两个后继并发恢复，不能把各自耗时相加。
- 每轮每臂独立预备，每个单元新建服务和版本。先分三轮按 A/C/O、O/C/A、A/C/O 运行同文件图，旧 O 只复核顺序和打乱，其余为 A/C。之后做单项筛选和独立组合对照。启用 ahead 诊断后 `refault.py` 的计数模式名单扩展，图摘要改变，计时分支与负载不变。前后分表，组合版重新跑 A 和 O 验证同图。见[计时与图摘要](parity/measurements.csv)、[逐次保存](parity/saves.csv)、[逐次恢复](parity/forks.csv)、[按臂汇总](parity/summary.csv)。

## 分项验证

1. [连续窗口](../../../idaxfs/linux/idax/standard-kvm/sequential.patch)只在已经形成的顺序窗口内复查位置、epoch 和完整页条件，再合并解析。首次访问、跳转、窗口更新、短读和跨界走原路径。[上批 N](NEXT.md)在打乱读误进单页解析 1,023 次，本批左右两路初读、回收后重读都为 0。该改动消除了误用，尚不能把全部时延差都归因于这个分支。
2. [稀疏扫描](../../../IDAX_sandbox/src/firecracker-standard/sparse.patch)只为有丢弃候选的 512 页区段读取 pagemap，相邻区段合并，稠密回整槽。失败保留 DATA。随后[按字跳过](../../../IDAX_sandbox/src/firecracker-standard/words.patch)只在完整 4 KiB DRAM 槽、两份日志和丢弃图共同确认时排除 64 页。原位保留软件脏位与 KVM 合并结果，重导不丢位。候选仍逐页判定，继承和 ZERO 条件不变。
3. [现场 FD](parity/lower.csv)验证 A 的只读 RAM 快照层使用缓冲 I/O，原集成版使用 O_DIRECT。显式 buffered 只切换当前服务的 RAM 下层，根盘继续 direct。两次单项直接读取和三次缓冲读取中，保存扫描中位 40.76 和 41.09 ms，写后报告为 132.56 和 75.56 ms，左右 shell 就绪约 203 和 153 ms。样本少且负载组成不同，保留额外页缓存成本。
4. [文件预读](../../../IDAX_sandbox/src/firecracker-standard/ahead.patch)在通过绑定、代次、连续区段和长度检查后，仅对已接纳的 4–512 页顺序请求调用 MADV_WILLNEED，后续标准 KVM 预填不变。ahead 独立诊断里顺读、映射的建议各触达 995、963 个目标页，打乱 0，不能将建议字节等同完成 I/O。无追踪首次顺序读 8.980 ms，右路 11.232 ms，随机写 20.414 ms，故不单独采用。
5. [空闲报告](../../../idaxfs/linux/idax/standard-kvm/report.patch)在持有 zone 锁时按节点、zone 和 order 核对已报告 buddy 块计数。仅在全部已报告时跳过链表或后缀，计数异常的档回退原扫描，保持原同步上报与确认。report 的三个写后报告为 0.533、0.220、1.168 ms，增量保存中位 165.667 ms。两次写者恢复 389 和 456 ms，单组不足以解释波动。[计数](parity/counts.csv)含共同祖先与后台报告，不能跨 VM 求和。

组合版单独诊断中，右路顺序和映射分别预填目标 1,018 和 1,015 页，打乱为 0。顺序首读 1,007 次单页合并，重读相同数量命中已安装项。持续映射重读的 1,024 页由 KVM 按需修复。六组诊断共 108 个 VMM（含准备），96 个窗口，外部标准预填 5,290 次。读完共享 1,024 页，回收至 0，重读恢复 1,024 页。

## 三轮同机对照

A 是上游，C 是只调整顺序判断的 sequential，O 是原 `--standard-restore both`。三轮 36 个计时单元，每种读法和写法各臂三次。表内中位数单位为 ms，原值和比值见[三轮对照](parity/medians.csv)。

| 操作 | A | C | O |
| --- | ---: | ---: | ---: |
| 顺序左 / 右 | 10.762 / 13.465 | 25.228 / 8.912 | 25.580 / 6.066 |
| 映射左 / 右 | 8.834 / 13.793 | 23.770 / 1.681 | 未测 |
| 打乱左 / 右 | 52.370 / 71.882 | 28.806 / 6.506 | 28.554 / 6.971 |
| 连续写含同步 | 12.860 | 21.545 | 未测 |
| 随机写含同步 | 11.391 | 20.377 | 未测 |

C 右路顺读比同期 O 慢 46.9%，右路打乱低 6.7%。上批 N 右路顺读 2.857 ms、打乱 14.616 ms。判定时不把两批各自的低值合成结果。来源布局和首个 4 KiB 的开销不固定。C 连续和随机写的 pwrite 部分分别为 12.852 和 12.310 ms，A 为 6.781 和 5.266 ms，差距已经出现在 fsync 前。

每臂 A、C 各有 15 次初始保存、15 次写后保存和 45 次恢复。首次保存中位为 1,176.106 / 635.513 ms，增量为 102.427 / 334.618 ms。C 写后空闲报告和 RAM 扫描分别为 130.942、79.134 ms。完整 FORK 的写者、左、右为 A 166.324 / 164.677 / 168.376 ms，C 191.625 / 253.809 / 226.813 ms。左右两路 shell 就绪后余时分别为 A 12.213 / 13.090 ms，C 65.134 / 36.084 ms。同步核验与事件循环排队有待分解，不据此归因于某一项接口。全流程中位为 A 4.235 s、C 7.012 s，其中冷启动中位 1.095 / 2.533 s。

## 历史真实任务

[opt18 的整图回执](../../evidence/pairs.csv)按 `case` 结尾 `zero-A`、`zero-C` 配对。每臂每图一次，均为旧版，不能用来给本批新版本报加速。A 构建 ID 相同，宿主、预算与图另记。右列为各图全部 create 的和，不是单次保存。

| 任务和 rollout | 内存 GiB | 工具数 / 保存数 | A / 当时 C 全程 s | A / 当时 C 保存总计 ms |
| --- | ---: | ---: | ---: | ---: |
| Django PATR | 4 | 39 / 7 | 20.636 / 16.536 | 8,681 / 6,680 |
| Django TVCache | 2.25 | 136 / 2 | 29.258 / 28.067 | 915 / 1,233 |
| Ruff BPO | 30.5 | 90 / 4 | 482.508 / 433.491 | 14,568 / 12,495 |

## 保留和后续触发条件

- 保留所有分项的独立开关和失败数据。右路顺序读若在相近分段数和首次页开销下仍慢，优先拆分已驻留条件下的来源解析、MMIO 和 KVM 提交时间，复核跳读不会触发。不能按测量结果事后挑选文件布局。
- 写调用差距已出现，下一次应在相同的未预读写者中独立采集写计数、元数据、首次触页与私有分离，先确认热点。保存优先分解冻结和摘要，历史[流式摘要](../../version-reclamation/results/MEASUREMENTS.md)有退化证据，没有直接启用。
- 恢复优先区分 shell 就绪后设备身份、RAM 映射、版本和驻留核验的耗时，以及同波事件循环排队。保留恢复确认顺序。冷启动差距也须单列。仅在同一候选保住顺序读、无随机退化，读写及保存恢复全部通过小样后，再做多任务、多 rollout 验证。

## 构建、验证和复算

[安装命令](../../../evaluation/setup/README.md#同机读写与保存恢复)按父构建、源输入和允许变更的制品校验，保留旧安装。O 为 `297a97f24cc0`，sequential 为 `e7e00dfa8494`，sparse 为 `19262d591c1a`，ahead 为 `78cf552efb2b`，report 为 `5233b3b9fde1`，combined 为 `6b9fe8a15bf6`。最后一项保留 report 内核和匹配探针，只替换 Firecracker。新候选均保持 128 KiB 恢复预算，私有 KVM 接口关闭。完整 ID 见计时表。

- `evaluation/run.sh test` 15 项、`evaluation/run.sh check` 5 图 4 段通过。另用下列 pytest 命令通过 115 项。sparse、ahead、combined 的 VMM 定向测试分别通过 20、21、24 项，覆盖双日志、回退、重导和未被标脏的候选复用。未运行完整 Rust 全库。原 NEXT 结果全量离线复算一致。
- 六个独立机制单元分别核验准备、gate、ept-held，含持续映射、错误代次、版本隔离、回收至零、同帧再共享、FLUSH 和退出。所有阶段的[外部 ioctl](parity/ioctls.csv)无私有调用或丢事件。[逐窗诊断](parity/diagnostics.csv)单列，不混入成本。首次 sparse 机制验证和 FD 观测期间有构建工作，不取其性能数值。
- 新批次在同一次已验启动下使用下列命令。换启动须重做能力验真。旧目录不可续跑。脚本固定输入和运行位置，先验证对应门槛再进入下一步。下面的分项顺序对应原批各次冻结，使用当前整套代码重开批次会生成新的脚本摘要。

~~~bash
set -eo pipefail
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/{standard-kvm,unpatched-host,shale-comparison}/tests evaluation/workloads/tests --ignore=evaluation/workloads/tests/test_entrypoint.py
K=/data/idax-standard-kvm-IHCqR5Uo
D=/data/idax-standard-after-FmJcydC0
Q=$(sudo -n mktemp -d /data/idax-agent-parity-XXXXXXXX)
sudo -n mkdir "$Q"/{meta,lock}
sudo -n cp "$D/host.json" "$Q/"
sudo -n cp "$K"/lock/{fixture,file_rq.ko} "$Q/lock/"
function run_parity_stage() {
    local entry="$1"
    shift
    sudo -n /usr/bin/python3 -Bu -m "improvements.standard-kvm.scripts.$entry" "$Q" "$K" "$@"
}
run_parity_stage after screen seq sequential
for n in 1 2 3; do run_parity_stage parity "$n"; done
run_parity_stage observe A C
for mode in sparse sparse-buffered ahead report; do
    if [[ $mode == sparse-buffered ]]; then
        run_parity_stage observe "$mode"
    else
        run_parity_stage after screen "$mode" "$mode"
    fi
    run_parity_stage trial "$mode"
done
run_parity_stage observe combined-buffered
run_parity_stage matched
~~~

在原机离线复算。旧版源清单及源文件存于本批 `lock/pre.tar`、`lock/seq.tar.gz` 和 `lock/probes.tar.gz`。旧版与新版分别锁定，不能用旧清单覆盖工作树。复算从已停止的单元重新检查图、写者与后继内容、RAM 层、设备、IO 策略、等待和清理。

~~~bash
Q=/data/idax-agent-parity-EaF9yqjU
out=$(mktemp -d)
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$Q"
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.parity.recompute "$Q" "$out/recheck"
sudo -n diff -rq --exclude='*.py' "$out/recheck" improvements/standard-kvm/results/parity
sha256sum --quiet -c improvements/standard-kvm/results/PARITY.sha256
~~~

## 清理

本批 24 个独立目录，75 个运行单元中含 61 个计时、12 个 gate 与 ept-held、2 个单独 FD 观测。所有服务清理回执 verified，无强停、遗留 VM、快照句柄或 ublk。已核对进程、打开文件、映射、挂载、实验 cgroup 和追踪实例，移除本批运行层、预备缓存、重复夹具和临时复算文件。保留独立安装、唯一夹具、源锁、外部私有回执约 60 MiB。回执索引 `meta/receipts.sha256` 的 SHA-256 为 `173151db811a34a627e7350727c16d84dad3f4b9ebc6f814239e55b495979951`。三份原计划摘要一致。
