# 单页读取与恢复选页复核

2026-12-22 · [原判据](../OPTIMIZATION.md#怎样判断达到或超过) · [上轮三组结果](RESULTS.md) · [验收](ACCEPTANCE.md)

**不切换部署。** 新组合 N 的顺序读、映射读在本批达到 K 的读窗和总时限。打乱读比同期 O 慢 45.7%，也超过 K 的两倍，停止扩大 N。单独验证恢复选择 R，未把各版本的好成绩合在一起计分。仍用 `evaluation/run.sh init NEW_BATCH --host-source off` 回到 B，未替换任何旧安装。

## 先看 4 MiB 小样

[逐窗诊断](next/diagnostics.csv)按来源、代次、偏移归属目标页。下表为右路首次读取。每行是独立准备的真实布局，来源段数不相同，不能直接比较绝对缺页数来估算加速。

| 模式 | 来源段 | 单页合并解析 | 顺序目标提示 | 预填完成页 | 顺序目标缺页 | 映射目标缺页 | 打乱目标提示 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| lookup | 3 | 1,016 | 6 | 1,020 | 4 | 1 | 0 |
| stream | 63 | 0 | 27 | 949 | 75 | 135 | 0 |
| fastlookup 即 N | 189 | 737 | 71 | 806 | 218 | 420 | 0 |
| restore 即 R | 3 | 0 | 6 | 1,020 | 4 | 1 | 0 |

- 首次顺序读取时，lookup 与 N 分别有 1,016、737 次命中单页解析入口。回收后对应次数走已安装项检查。单次解析计数包含查无来源后的正常回退，不能折算成已省的 I/O 次数。打乱首读在 N 有 1,023 次单页解析，仍有 1,024 个按需目标页。保持映射重读时两路已有 PTE，目标预填为零，按需修复 1,024 页。
- 单测 stream 时，右路首读和重读各过滤 3 条短提示。该布局中节省的请求少，丢掉的页仍需按需修复。没有同一物理布局的净收益证据，因此没有启用组合中的短段过滤，也没有跑 faststream 或 full。
- 每种读序两路读完共享 1,024 页，成功驱逐后为 0，重读恢复 1,024 页。stream 顺序读与 R 打乱读第一次回收仍有 5 页、1 页，现有夹具在原窗口内第二次回收后清零。其余读序一次清零。额外的 [gate](next/gate.csv)、持有映射与并发边界检查覆盖 lookup、N 和 R。stream 仅做三种读序与错代拒绝。未覆盖同字节并发写时的所有交错和真实槽位并发复用。外部追踪与 VMM 自报见[调用表](next/ioctls.csv)。

## 无追踪小样与回归判断

[原始读窗](next/timings.csv)有 K 旧九个单元和新十八个单元。O 是相同启动下重新交替运行的对照，和[原 O](after/comparison.csv)分列。每轮顺序、映射、打乱各一对，依次 O/N、N/O、O/N。关掉写计数、页诊断与时间线。右路开始时 1,024 页均已驻留。读窗按原门槛 ≤ K，总时间含打开、映射和关闭，按 ≤ 1.05 K。为防止丢失 O 已有收益，[对照表](next/comparison.csv)另按同样比例检查本轮 O。判定使用原始纳秒。

| 右路 ms | K 中位 | 同期 O 中位 | N 中位 | N/O 三对 | N 对 K |
| --- | ---: | ---: | ---: | --- | --- |
| 顺序读 | 3.640 | 4.413 | 2.857 | 3.174 / 0.307 / 0.550 | 通过 |
| 含打开关闭 | 3.661 | 4.436 | 2.865 | 3.188 / 0.306 / 0.548 | 通过 |
| 映射读 | 3.688 | 2.319 | 1.525 | 0.668 / 0.175 / 3.504 | 通过 |
| 含打开关闭 | 3.984 | 2.484 | 1.633 | 0.670 / 0.177 / 3.485 | 通过 |
| 打乱读 | 7.296 | 10.031 | 14.616 | 1.509 / 1.023 / 0.834 | 未达 |
| 含打开关闭 | 7.329 | 10.068 | 14.675 | 1.506 / 1.022 / 0.832 | 超限 |

- 顺序读、映射读中位数比同期 O 低 35.3%、34.2%。但 N 顺序读范围 2.425–10.141 ms，映射读 1.522–8.126 ms。mmap 的 guest 算法未变，不能将波动归功于单页解析。顺序读第一对 O 和 N 的右路 VM 合计读提示分别为 69、18 次，提示累计 0.341、1.596 ms，首个 4 KiB 分别为 0.325、1.005 ms。第二对按 N/O 反序，N 发送更多提示却更快。请求数不能单独解释耗时。
- 打乱读的六台右路 VM 的 read 提示都为 0。N 最快样本 3.915 ms 和最慢样本 15.140 ms 相差近四倍。三轮 N/O 快慢不一致，不能证明慢样本由优化导致，也不能据此放宽回归限制。每次右路相对写者的 guest 注册计数都多 2 个区域，注册增量覆盖整个子机，未精确分离到读窗。独立诊断的 cpufreq 驻留上下限只覆盖处理过目标缺页的 CPU 在命令区间内记录的策略值，不能用来校正实际耗时或推算 vCPU 实得时间。
- [额外成本](next/costs.csv)保留准备、关闭、释放、CPU、峰值、读写、压力和 FLUSH。三项小样 N 对 O 的 CPU 中位变化在 −3.6% 至 +3.8% 内。左路顺序、映射、打乱中位数从 26.591、24.708、29.334 ms 变为 26.216、23.623、28.564 ms。含准备共 90 个 VMM，私有调用为零。保留所有慢值，未按频率、来源段或首个页面耗时筛选。不同轮次布局不同，K 跨启动，本批仅报告点估计。

## 仅保留恢复选页的 R

[恢复明细](next/restore.csv)和[开销](next/graph_costs.csv)按前缀与整图诊断分开。R 仍用 O 的原读法。诊断只在 `--trace-fork` 时，从已绑定的 RAM ublk 设备读取 stat 和预读配置，前后核对 diskseq。读数是 shell 就绪后核验期间该设备代次的累积量。同代共享的读数不能相加，也不能视为独占流量或实际从物理盘读出的字节。

- Xarray 首波的四路都命中快速选择。原父代的 144 条提示中最长 280 KiB，复算四个子机均在相同增量坐标取前 128 KiB。对比[原 O 单前缀](after/restore.csv)，提示处理从 53–189 µs 变为 1.4–3.4 µs。FORK 为 310–345 ms，原 O 为 302–345 ms。最晚首工具反馈为 2.171 s，原 O 为 2.117 s。不能由选择耗时下降推出整波更快。
- Xarray 另一个前缀的[六对实际读者](next/readers.csv)各有 79–183 个共同需求基底页，全部同帧，未观测为 0。增量共同需求为 0，共享数和比例留空。没有将不同配对相加，也未外推到其他波次。
- Ruff 首次保存点的 R 快速选择处理 2,889 条提示用 0.038 ms，选中最长 16 MiB 增量段前 128 KiB，父代保存的坐标复算一致。实际同步预填为 253.873 ms，FORK 为 597.874 ms，首工具反馈为 812.833 ms。旧 O 跟踪前缀分别为 4,096 条、7.127 ms、1.057 ms、538.525 ms 和 3,220.990 ms。旧 O 还存在丢追踪的反例，见[原记录](SCREENING.md)。不同布局和运行环境波动明显，不能把 254 ms 都归因于提示处理。
- [原版 Linux 6.19.9 嵌套验证](next/refault.csv)使用相同 R 制品，API 12、标准预填、只读槽与 EPT 可用。隔离探测返回 ENOTTY。gate 和三种驱逐重读通过，[逐窗记录](next/reads.csv)仅用于功能核对，不与裸机混算。未验证 N 在 L1 上的兼容性。

### Ruff 后续恢复

[单次诊断](next/diagnostic_ruff.csv)完成 90 次工具、4 个保存点、16 次恢复、91 个零等待事件和 13/13 终验。所有恢复都用一个 128 KiB 标准请求，逐次核对代次、范围和预算。只保留了冷启动父代的完整提示列表，可从原始提示重算第一保存点各次恢复的最长段。后续保存点未导出全部候选，不能声称逐次独立复算过排序。以下各列分别取[对应恢复](next/restore.csv)的中位数，区间有重叠，不能相加。

| 组别 | FORK ms | 启动 ms | 装入 ms | 提示处理 ms | 标准预填 ms | 恢复与解冻 ms | 等待 guest 服务 ms | 重连 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 主干四次单路 | 464.35 | 35.18 | 8.69 | 0.038 | 0.473 | 88.96 | 161.13 | 59.76 |
| s0、s1 八路 | 803.26 | 280.33 | 6.87 | 0.028 | 0.057 | 110.82 | 186.03 | 73.31 |
| s2 四路 | 1,634.76 | 28.53 | 9.60 | 0.031 | 0.066 | 674.00 | 503.11 | 299.83 |

- [旧六轮](after/forks.csv)末波 FORK 中位数 B 为 1,490–1,702 ms，O 为 1,486–1,756 ms，均慢于同轮的八路组。R 中也出现该方向。末波四个设备代次互不相同，预读配置均为 128 KiB。就绪后每个设备观测到 1,919–2,145 个已完成读请求、197.53–222.14 MiB，四路合计约 829.5 MiB。s0 与 s1 每两个同父分支共享一个设备代次。统计不能测出每个 128 KiB 范围实际使用了几页。
- [末波监控](next/wave.csv)从首个 s2 启动到首个 shell 就绪，只用完全落入区间的采样端点。旧六次中较慢四窗的 cgroup 文件缓存净增 732–856 MiB，主缺页 6,086–7,125 次，ublk 守护进程占 0.83–0.99 核。较快两窗净增 240–257 MiB。R 窗口内有 920.60 ms 的采样覆盖，净增 496.89 MiB，主缺页 4,291 次，守护进程占 0.72 核，尚无首工具开始。延长到末个 shell 就绪时已有一个分支启动工具。缓存变化包含其他文件，不能充当 RAM 设备读量。
- 整图用时 411.706 s，FORK 中位数 803.262 ms，首波 391.154 ms。首工具 P95 为 21.443 s，超过 K 的 105% 参考线 21.025 s。该值来自 trunk6-s2。单次跟踪不能证明达标或稳定回归。全图 VMM 与准备共 18 个，私有调用、标准请求失败和内存触顶均为 0。正式 B/O 三轮未重跑，此处没有评估 R 的无追踪整图收益。

### 决定与下一步

1. N 和 R 都保留为显式实验，原机继续用 B。当前证据不足以把随机读退化归给首个页注册、频率或解析中的任何单项。优先在能重复观察首读慢窗时拆分 vCPU 运行与排队、注册和标准预填。再试仅在已确认连续窗口内合并解析，保留跳读的原逻辑。必须重新检查三种读窗和总时间。
2. 末波慢段集中在恢复运行、解冻、服务就绪和重连。没有依据扩大预填或延迟确认。下一次应先区分 RAM 实际需求与预读，核对分支首工具。若证实多余读取集中在新建 RAM 设备，可独立测试较小预读，限定本批新设备且在开放前读回，不改共享中的设备或全机配置。八路启动耗时单独核对设备创建次数。若不能同时保护其他成本，不扩大到正式实验。

## 环境与复现

原机仍是 [D 的同一次启动](AFTER.md#重启与构建)。保持 NUMA 0、CPU 8–54 偶数、schedutil、2 vCPU、8 GiB guest、30.5 GiB 上限、禁交换、原镜像、固定输入、`demand_batch=Y` 和同机 FLUSH。未加等待、额外预热或同步，未改全局调频、缓存或引导。

- [独立构建](../../../evaluation/setup/fast_build.py)从 O 的安装核对到 B，只替换 kernel 和 Firecracker。新构建 ID 为 `9427b48fae9d542d840759d50d42b0c7f4b971eef976d16aecdd84e93f817f61`。重新编译的 file_rq.ko 与原来的摘要一致，仅用于诊断。首次安装可按[构建说明](../../../evaluation/setup/README.md#标准-kvm-候选)执行。不能覆盖已存在的目录。
- 原 O 用 `--standard-restore both`。N 用 `--standard-fast fastlookup`，即 `standard_prefault=3`、`standard_read_opt=1` 和 `fast_order=true`。两者都关闭宿主私有接口。阶段脚本的 `fast-` 前缀指构建，后面的 `fastlookup` 才是模式。`fast_order_used` 独立记录是否实际走过快速选择。
- [guest 补丁](../../../idaxfs/linux/idax/standard-kvm/fast.patch)只合并整页对齐、非前探单页读的元数据解析。命中已安装项时在页槽锁内重验绑定和代次，复制路径仍独立固定并核对槽位。未安装时走原激活的脏范围、序列号和重试检查，临时数组只活到本次调用结束。单独的 `stream` 仅过滤读预测中 2–3 页的短段，保留推进位置，不过滤 mmap。
- [VMM 补丁](../../../IDAX_sandbox/src/firecracker-standard/fast.patch)只在关闭私有提示、已合并有序、首个最长段足够覆盖 128 KiB 时避免构造完整排序结果。完整验证所有提示后才执行，短段、无序、重叠等回到原合并排序。不改变父代保存的提示、子机映射和首条最长段的平局规则。

下列命令用于同一启动、输入已核对的独立复现。每步必须检查上一项的回执，不能将失败单元用于下一步。`screen` 与 `prefix` 运行在新建目录，自动审计和释放。输入与旧 O 只读复用。`recheck` 冻结这组小样的锁，禁止在运行中切换构建或脚本。

~~~bash
set -euo pipefail
K=/data/idax-standard-kvm-IHCqR5Uo
D=/data/idax-standard-after-FmJcydC0
N=$(sudo -n mktemp -d /data/idax-standard-next-XXXXXXXX)
sudo -n mkdir "$N"/{meta,lock}
sudo -n cp "$D/host.json" "$N/"
sudo -n cp "$K"/lock/{fixture,file_rq.ko} "$N/lock/"
sudo -n /usr/bin/python3 -B - "$D" "$N" <<'PY'
import json, sys
from pathlib import Path
d, n = map(Path, sys.argv[1:])
(n / "lock/original.json").write_text(json.dumps(json.loads((d/"final.json").read_bytes())["O"]))
PY
scripts=improvements.standard-kvm.scripts
standard_followup() {
    local script=$1
    shift
    sudo -n /usr/bin/python3 -Bu -m "$scripts.$script" "$N" "$K" "$@"
}
standard_followup after screen lookup fast-lookup
standard_followup after screen stream fast-stream --short
standard_followup after prefix restore-ruff fast-restore ruff-first
standard_followup after screen selected fast-fastlookup
standard_followup recheck micro
~~~

N 因打乱读回归止于小样。为隔离恢复选页，后续 R 始终用 `--standard-fast restore`，`standard_read_opt=0`。独立运行 Xarray 首波和逐页核对。干净 L1 用 D 的原版内核，只复核功能。Ruff 末波无法在首个保存点重现，只有 R 的三个前缀、文件诊断、L1 与选页复算均通过才进行一次独立整图诊断。此项开启 `--trace-fork`，不计入正式比较。

~~~bash
standard_followup after screen restore fast-restore
standard_followup after prefix restore-first fast-restore first
standard_followup after prefix restore-readers fast-restore readers
sudo -n cp "$D"/meta/stock.{bz,config} "$N/meta/"
sudo -n bash -ec 'cd "$1/meta" && sha256sum -c -' _ "$N" <<'SHAS'
1666a0dad66871ea2dc6d3b2b266d2896b59a6dce2ca23d9a415c581f4ab730d  stock.bz
b21dba17e23f699cd8389779a2876ccb6e4010dccc20ecf93ec981556d910e09  stock.config
SHAS
sudo -n numactl --physcpubind="$(seq -s, 1 2 31)" --membind=1 \
  /usr/bin/python3 -Bu -m improvements.unpatched-host.scripts.stock \
  "$N/l1" "$N/meta/stock.bz" "$N/lock/fixture" --standard-kvm fast-restore
standard_followup recheck waves
~~~

## 从已停止的批次复算

本批私有目录的 `meta/receipts.sha256` 含 979 项，清单摘要 `2fe6022ac7b22a7de4870f2b07c7ee27a47f4acb07f6a41ad61cd0c170dbca00`。前一轮的 [AFTER.sha256](AFTER.sha256) 对应当时文件，可在 `N/lock/pre.tar` 解到的独立目录用 `N/lock/AFTER.sha256` 验证，不能直接对当前工作树核验。
[复算入口](next/recompute.py)重新验证目标、策略、构建、图、顺序、两路哈希、驱逐、同帧、错代、子机、反馈、预算、计时和清理。用只读的 [K](BASELINE.md) 与 [D](AFTER.md) 对齐旧基线。微测时的调度器原件存于 `N/lock/recheck.micro.py`，其后将整图诊断限定为单独的 R。四个独立诊断的脚本锁仅允许该调度器有差异。工作树当前版本可用于新批次，禁止用它续跑旧计时。

~~~bash
set -euo pipefail
K=/data/idax-standard-kvm-IHCqR5Uo
D=/data/idax-standard-after-FmJcydC0
N=/data/idax-standard-next-Q7uglwbb
out=$(sudo -n mktemp -d /data/idax-verify-next-XXXXXXXX)
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$N"
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.results.next.recompute "$N" "$K" "$out/next"
sudo -n /usr/bin/python3 -B improvements/standard-kvm/results/next/wave.py "$D" "$out/next/wave.csv" --diagnostic "$N/waves"
sudo -n diff -rq --exclude='*.py' "$out/next" improvements/standard-kvm/results/next
sudo -n rm -r "$out/next"
sudo -n rmdir "$out"
~~~
