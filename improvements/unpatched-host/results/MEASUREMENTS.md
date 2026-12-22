# 实验环境与复算

2026-12-21 · [验收](ACCEPTANCE.md) · [原计划](../PLAN.md) · [构建与探针](../../../evaluation/setup/README.md)

## 实际构建与能力

- 物理机为双路 Intel Xeon Platinum 8562Y+，128 个逻辑 CPU，约 503 GiB 内存。Linux `6.19.9-idax-asb-host`，启动标识 `2ea6177f-663d-4c90-8438-d699534376d5`，EPT 和 nested 为 Y。正式回放绑 NUMA 0、CPU 8 到 54 的偶数核，频率策略 schedutil。诊断绑 16 到 30 的偶数核。数据盘 PERC H755 Front，`/dev/sda1` ext4，`rw,relatime,stripe=64`。THP 为 madvise。无 swap，每组 cgroup 的 swap 上限为 0。
- [宿主能力](hosts.csv)由独立进程在空 VM 上探测，KVM API 12、只读槽 81、标准预填 236、EPT、ublk 与 cgroup v2。H0 支持私有请求，原版 H2 为 ENOTTY。探测不计入 VMM 调用。两个物理机组共用同一次启动。保留全局 KSM run=1，逐 VM 核对 `ksm_merge_any=no`、`ksm_mergeable=no` 和合并页为零。未修改全局策略。L1 的 KSM run=0，QEMU 也禁用合并。
- 常规 C 构建 `6be21be02761d51647922d98189edeb54bbcd128daf6fc9b3e8ff2c68e40951e` 保持原样。[独立构建器](../../../evaluation/setup/host_build.py)只更换 Firecracker，三组使用 `ceba57acf8a5394f6e56077ef3985dcc4ea0dcda84a759743d4a1f60b7a972c5`。见[制品与锁的 SHA-256](inputs.csv)。私有 `formal/lock.json` 包含 125 个脚本及图文件的单项 SHA-256，表中 scripts 为路径到摘要的规范 JSON 摘要，schedule_lock 为整个锁的摘要。
- [实验补丁](../../../IDAX_sandbox/src/firecracker-host/source.patch)在创建只读设备前读取 `IDAX_HOST_SOURCE`。on 必须同时收到 `IDAX_REQUIRE_KVM_SOURCE=1`，off 要求后者不存在。冲突、缺项、读回不合均失败。两组都校验来源、只读映射、版本、保存提示、重绑和同步预填。统计保留在当前 VMM，恢复时重新计数。宿主仍须提供标准能力和部署权限，guest 继续使用 IDAX 内核、设备和用户态服务。
- C 保持增量封层、主动交接、auto 压实、选择性压实、既有 GC、RAM ZERO、正文直接 I/O、DAMON、空闲页报告与写回 FLUSH。每 VM 2 vCPU、8 GiB，恢复同步预算 131,072 B。正式图 `demand_batch=Y`。不关 seccomp，不更改原命令、等待和限额，不额外预热或清全局缓存。每批独立启动服务和准备镜像，首个 VM 前核验受管后备零驻留。FLUSH 只代表本次同机恢复合同，未做掉电试验。

## 从私有回执复算

现行目录保留制品摘要、宿主身份、24 个正式单元及配对统计。逐请求、逐页与恢复明细随 16 张表一起在 `9838113c` 回查。在原测量机的仓库根运行下列命令，无需启动 VM。原始日志、反馈、页框和地址只留在权限受限的私有批次。导出目录必须不存在。

~~~bash
set -euo pipefail
D=/data/idax-h0-BRypIcW5
out=$(mktemp -d)
sudo -n /usr/bin/python3 -B -m improvements.unpatched-host.scripts.report "$D" "$out/tables"
test "$(find "$out/tables" -name '*.csv' | wc -l)" -eq 16
for file in "$out"/tables/*.csv; do
    git show "9838113c:improvements/unpatched-host/results/${file##*/}" | cmp "$file" -
done
sudo -n rm "$out"/tables/*.csv
sudo -n rmdir "$out/tables"
rmdir "$out"
~~~

[诊断复算](../scripts/diagnostics.py)和[配对复算](../scripts/report.py)校验原始回执后再导出。只需复核阈值时，按 [cells.csv](cells.csv) 的 graph、pair、mode 取同对 off/on。先逐对求比再取中位数。原值与绝对差保留单位，零分母不填比值。CSV 最多保留六位小数，判定使用原始精度。

| 表 | 口径 |
| --- | --- |
| ioctls、vms | 诊断从进程出生开始的独立计数及每个成功 VMM 的退出读回。准备和回放分开，vm 为各阶段内的序号。私有 `0x4028aee1` 与标准 `0xc040aed5` 分列。拒绝启动没有 ready 或 exit 读回，外部总数仍包括它。恢复预算和完成量来自 ready，退出时须相同。 |
| sharing | 复用[版本关联](../../file-lifecycle/scripts/edges.py)，只计算存活且未被覆盖的祖先或新增版本。先按 ext4 文件代次与偏移匹配两路成功读取，再按来源、代次、偏移交集核对需求和三轮交替 PFN。每个来源的继承、双读、双路 DAX、稳定相同、不同和缺失分列。首读时 inherited 和 added 分别为沿冻结前缀继承和子路新加入的普通页，absent 为未见普通页。它们来自 guest 页缓存事件，不代表宿主物理内存节省。 |
| gate | 4 MiB 文件，校验两路修改前、左改及右路再次读、两个旧根重开与孙代共七次三段摘要，另查权限、大小、RAM 标记和冻结链。共享分母只取第一次双路读。 |
| refault、reads | 4 KiB 一页。pread 顺序读，mmap 只读逐页复制，shuffle 用种子 19 打乱同一组页。先左后右，再只对本诊断服务回收文件页并对本文件建议驱逐，核实 mincore 和 PFN 后由仍存活的两路重读。guest 重新打开文件，保留 VMM 绑定。changed 为前后均稳定配对且换帧的偏移数。 |
| forks、saves、waves | 逐分支恢复、首工具和保存原值。first_ms 含恢复和录制等待，first_event_ms 为工具事件，first_tool_ms 取实际 tool_wall_ns。无首工具留空。P95 用向上取整的最近秩。波内 span_ms 为首事件至最后退役，排除 RELEASE。各项累计耗时可重叠。 |
| [cells](cells.csv)、[pairs](pairs.csv)、[summary](summary.csv) | 每次回放、每对及按图分组。elapsed_ns 含录制等待、校验动作与句柄释放。prepare_s 含初始化与镜像准备。close_ms 为服务关闭，drain_ms 为图结束至服务关闭完成，released_ms 再含离线 RAM 检查、验证和运行目录释放。后两项嵌套，未测物理盘全部写回。load1 为全机一分钟负载，不能剥离本批自身。 |

`reads` 的 first_ns 与 elapsed_ns 只计 guest 取数据，不含启动 Python、打开、映射建立调用和计算摘要。demand_B 是匹配到成功需求读或文件缺页的不同目标页字节数，不含投机 fault-around。file_read_B 为重合 LBA 的 guest 块读完成量。read_bytes 是整条命令窗口 VMM 进程的读量，含其他文件。pf_taken、pf_fixed 和 mmio_exits 为 KVM 每 VM 的整窗增量。不能把这些数都归给目标文件。首次左读前实际仍有 1 页驻留，右读前全部驻留。回收请求还可能驱逐同一诊断服务的其他文件，重读时不能用进程读量推算单一来源读放大。

## 重新实验

以下命令面向本机已有的[安装与依赖](../../../evaluation/setup/README.md)。新批次应使用新目录。先检查磁盘、CPU 绑定、KVM 嵌套、registry 和空闲设备。需要重建时只构建缺少的制品。

~~~bash
evaluation/run.sh test
evaluation/run.sh check
D=$(mktemp -d /data/idax-h0-XXXXXXXX)
mkdir "$D/meta"
S=improvements/unpatched-host/scripts
R=$PWD/evaluation/run.sh
sudo -n /usr/bin/python3 -B "$S/capabilities.py" patched > "$D/meta/h0.json"
for mode in on off; do "$R" init "$D/$mode" --host-source "$mode"; done
"$R" file-build "$D/on"
cp "$D/on/fixture" "$D/off/fixture"
sha256sum IDAX_sandbox/build/inputs/linux-6.19.9.tar.xz "$D/on/fixture" \
  IDAX_sandbox/build/opt19-next/{probe/ownership,file_rq/file_rq}.ko > "$D/meta/sources.sha256"
~~~

若已有独立使用中的 `file_rq.ko`，不要覆盖。在核对 guest 构建后只用 [file-build 的 gcc 命令](../../../evaluation/run.sh)编译 fixture。每组只使用本组准备的镜像及运行目录。追踪实例只针对本命令及后代，按 TGID 和 VMM 双向核对。

~~~bash
function idax_host_trace {
    local batch=$1 label=$2 command=$3
    shift 3
    sudo -n numactl --physcpubind=16,18,20,22,24,26,28,30 --membind=0 \
      /usr/bin/python3 -B "$S/trace.py" "$batch/$label-trace.json" \
      "$R" "$command" "$batch" "$@"
}
for mode in on off; do
    idax_host_trace "$D/$mode" prepare prepare C django
    idax_host_trace "$D/$mode" lifecycle lifecycle django
done
for mode in on off; do idax_host_trace "$D/$mode" file-io file-io gate C gate; done
for mode in on off; do idax_host_trace "$D/$mode" ref1 file-io refault C ref1; done
for mode in off on; do idax_host_trace "$D/$mode" ref2 file-io refault C ref2; done
~~~

取各批唯一的 `prepared-caches/idax-full/*/` 下的 host-source.jsonl、preparation-cleanup.json 和 flush-audits.json 备份至批次根。检查成功回执和释放后，用[批次清理函数](../scripts/paired.py)只移除该批的 runtime 及 prepared-caches。第一次 gate 后才增加 refault，H0 与 H2 的 gate 图输入仅 run.py 的摘要不同。复算时校验各自完整图摘要，再核对其余输入、波次及全部参考摘要相同。当前代码增加了后续诊断，新执行的诊断图摘要随脚本变化，不能混入既有批次。

### 原版 Linux

从 [sources.lock.json](../../../IDAX_sandbox/config/sources.lock.json) 的原始归档解到空目录，只以宿主构建的 .config 为配置起点。不运行会安装补丁的 prepare.py 和 build-host.sh。下例直接包含最后补齐的 USER_NS。本次先后构建两次，时间和构建序号会改变镜像摘要。

~~~bash
archive=IDAX_sandbox/build/inputs/linux-6.19.9.tar.xz
echo "c16068a3af12e3943dee3b1eef57ca70229c069128bfa1184fb3f48b219d55bf  $archive" | sha256sum -c -
mkdir "$D/kernel"
tar -xJf "$archive" -C "$D/kernel"
T=$D/kernel/linux-6.19.9
cp IDAX_sandbox/build/integrated/kernel-host/.config "$T/.config"
"$T/scripts/config" --file "$T/.config" --set-str LOCALVERSION '-stock-l1' \
  -e KSM -e FTRACE -e FTRACE_SYSCALLS -e KPROBE_EVENTS -e PERF_EVENTS \
  -e DEBUG_FS -e BSD_PROCESS_ACCT -e CGROUP_CPUACCT -e USER_NS
export KBUILD_BUILD_USER=idax KBUILD_BUILD_HOST=lab
make -s -C "$T" olddefconfig
make -s -C "$T" -j42 bzImage
cp "$T/arch/x86/boot/bzImage" "$D/meta/final.bz"
cp "$T/.config" "$D/meta/final.config"
cp "$T/modules.builtin" "$D/meta/final.builtin"
numactl --physcpubind=1,3,5,7,9,11,13,15,17,19,21,23,25,27,29,31 --membind=1 \
  /usr/bin/python3 -Bu -m improvements.unpatched-host.scripts.stock \
  "$D/l1d" "$D/meta/final.bz" "$D/on/fixture"
cmp "$D/l1d/config" "$D/meta/final.config"
sha256sum "$D/meta"/final.{bz,config,builtin} "$D/l1d/"{config,modules,version} > "$D/meta/stock.sha256"
~~~

[QEMU 启动器](../scripts/stock.py)使用 8.2.2、q35、host CPU、16 vCPU、32 GiB 内存和独立 64 GiB 稀疏 ext4 盘，virtio-blk cache=none。构建盘在退出时清理。[L1 初始化](../scripts/stock-init.sh)只在 PID 1 和指定内核下运行。[实验脚本](../scripts/stock-run.sh)核对同一构建标识，使用统一入口初始化及对应的 Python 模块执行。归档、运行时配置、内建模块清单和启动镜像均留摘要，`/proc/modules` 为空。诊断模块装在 L2 guest。标准宿主内核为 `6.19.9-stock-l1`，GCC 13.3.0，binutils 2.42，启动标识 `888cf4dc-dfe4-4d07-865c-4ea592b818dd`。原版内核的独立启动用于兼容性判断。

### 完整图

在功能诊断和原版虚机关停后单独串行运行。两图冻结摘要分别为 Django `e3205b34efa308cf5011e5faab02d76b1f9103546213537efee74ee248df45c2`、Ruff `05bb29888d5825eccbdfd511f844000529f9b7981de971f576e979fc3884b650`。镜像内容摘要见 cells 表。每次独立执行 init、prepare、replay，并在下一次开始前释放自己的服务和后备。

~~~bash
sudo -n /usr/bin/python3 -Bu -m improvements.unpatched-host.scripts.paired "$D/formal"
~~~

[执行器](../scripts/paired.py)在开始前锁定六轮，每轮先 Django 后 Ruff。奇数轮 on → off，偶数轮 off → on。Django 用 `C --wait recorded --cap 4`，Ruff 用 `C --wait recorded --cap 30.5`。关闭逐页事件、额外驱逐和外部 ioctl 追踪，保留 VMM 的轻量读回、可写层代次审计和图外 RAM 核验。正式数据只在同一图、同一轮的 H0 两组之间配对。

## 排除与修正

- 最初的生命周期入口提前导入了工作树中缺少的 late 模块。改为只在相应实验入口加载。没有把导入失败计作 VM 运行。第一份 H0-on 生命周期追踪识别了 3,998 次私有调用，漏掉 12 次标准调用。原因是系统调用参数扩展为带符号的 64 位值。修正[过滤与解析](../scripts/trace.py)，以两种宽度核对后重跑。旧回执只作失败记录。
- 早期 Django 先导对整体排除。开启组 71.709 s，结果摘要 `265fb8c421fbac135e052c6b87c189097e3b038a67996c3e1083a5eef5115f9e`。图已通过，图外校验却直接索引缺省的 source_trace 字段。修正后用原回执核对。关闭组在末次 RELEASE 后报 `writable native upper shared across VMs`，结果摘要 `b83e8b4c07eb1203472a3b507e6c54ab61be4acd81cafc7e635e991bee74e06b`，没有有效整图时间。两组各 78 项非等待动作的命令、规范化反馈和状态与原图一致，摘要同为 `f6be597f9f3dfd1a703e93cc808727d6cc78013e331e8d2ac35a1479d52068eb`。无 OOM，服务释放均通过。
- 先导关闭组只有失败末段事件，缺少 ext4 inode 代次，无法判断是跨 VM 共用可写层，还是退出后编号被复用。暂停放大，复用[代次审计](../../../evaluation/workloads/runner/vm/dax_evidence.py)，在封层前、保存和派生后记录可写层实际代次。同代冲突或缺失证据仍失败。先在反向的 ref2 受控试验核验，再重新锁定完整六轮。正式第一轮 Django 开启组观察到一次异代编号复用。不能用这条记录反证此前告警。
- 原版 L1 引导和准备过程中分别修正挂载工具、缺少 NumPy、系统标识及证书元数据。较早的原版内核完成冷启动及 FLUSH 后，零驻留核验因没有 `/proc/thread-self/uid_map` 失败。保留原检查，在相同干净源码配置启用标准 USER_NS 后重新构建。失败引导和能力探测均不计入最终 L1 功能批次。

## 独立归因与候选

完整图正式批次结束、核对锁后，另接入 `--trace-fork` 和文件缺页诊断入口。原锁保留当时的 run.sh、runner/run.py 和 evaluation_runtime.py 摘要。后续批次不续写正式回执。两项都从全新目录、独立 prepare 开始，沿用对应组的 CPU 绑定和原始二进制。每批在确认无引用后复制准备回执并清理。使用上一节的 D、R、S 和 idax_host_trace。

~~~bash
function idax_save_preparation {
    sudo -n /usr/bin/python3 -B - "$1" <<'PY'
from importlib import import_module
from pathlib import Path
import shutil
import sys
paired = import_module("improvements.unpatched-host.scripts.paired")
cell = Path(sys.argv[1]).resolve()
prep, = [p for p in (cell / "prepared-caches/idax-full").iterdir() if p.is_dir()]
for name in ("host-source.jsonl", "preparation-cleanup.json", "flush-audits.json"):
    shutil.copy2(prep / name, cell / name)
paired.cleanup(cell)
PY
}
function idax_restore_diagnostic {
    local label=$1 mode=$2 batch=$D/restore/$1
    "$R" init "$batch" --host-source "$mode"
    for stage in prepare replay; do
        if [[ $stage == prepare ]]; then
            args=(C django)
        else
            args=(django-patr C --wait recorded --cap 4 --trace-fork)
        fi
        sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 \
          /usr/bin/python3 -B "$S/trace.py" "$batch/$stage-trace.json" \
          "$R" "$stage" "$batch" "${args[@]}" || return 1
    done
    idax_save_preparation "$batch"
}
function idax_ept_diagnostic {
    local batch=$D/attribution/$1
    "$R" init "$batch" --host-source "$2"
    cp "$D/on/fixture" "$batch/"
    idax_host_trace "$batch" prepare prepare C django &&
      idax_host_trace "$batch" faults file-io "$3" C faults &&
      idax_save_preparation "$batch"
}
mkdir "$D/restore" "$D/attribution"
idax_restore_diagnostic off off
idax_restore_diagnostic on on
idax_ept_diagnostic on on ept
idax_ept_diagnostic off off ept
# 本次在热文件上观察到连续需求的二级缺页增加后才测试 N
idax_ept_diagnostic candidate off ept-n
idax_restore_diagnostic on2 on
idax_restore_diagnostic off2 off
~~~

逐路恢复诊断按工作目录对应的根盘来源匹配具体 VMM，再核对沙箱、分支、单调时钟区间、标准预填上限及完成量。prefault_ms 是 restore_windows_ms 的子项。第一组诊断先关后开，第二组先开后关。正式逐路数据（历史表 `forks.csv`）中的 request_ms 只到服务返回，reconnect_ms 包含持久 shell 重连，remaining_ms 是整个 FORK 中剩余的运行与证据采集。不能把三者各自的中位数相加。波次表以首个 FORK 开始、最后一个 FORK 结束计算 fork_span_ms。sampled 列使用包含该窗口的最近两侧 cgroup 采样点，约 100 ms 一次。它还包含并发分支已开始的活动，主缺页计数不等同于 EPT 违规。

目标页 EPT 只计私有 tracefs 实例中当前 VMM 线程的 `kvm_page_fault`。由只读槽内本轮有效绑定重新计算 1,024 个页坐标，先按范围过滤，再按精确集合统计。ept 为事件次数，ept_pages 为去重页数。同步预填主动建立映射本身不算访问触发的 EPT 违规。N 同时改变 guest 的批量和等待，不能按预填增量反推目标页命中。表内的标准预填量、MMIO 和进程读量仍是整条命令窗口，时间只作诊断。
