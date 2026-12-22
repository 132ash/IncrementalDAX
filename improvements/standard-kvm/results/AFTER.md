# 原宿主实验方法与回执

2026-12-22 · [第三步原文](../OPTIMIZATION.md) · [小样与失败](SCREENING.md) · [验收](ACCEPTANCE.md) · [K 基线](BASELINE.md) · [首轮测量边界](MEASUREMENTS.md)

两张图均显式使用 `--wait zero --cap 30.5`。保留 Ruff 的 91 个 WAIT 边界，原动作、失败、并发、保存确认、父退出、首工具反馈、验证和释放均计入原时间范围。准备和图后的清理另列。没有改启动配置、主动重启、调频、全机缓存或 KSM。验证范围为同机 FLUSH 与恢复。

## 重启与构建

- 使用[持久切换交接](BOOT.md#重启后交接)确认启动。内核为 `6.19.9+`，启动标识含换行的摘要变成 `5f705e83f038ec9e6ecf6bab31b1b2feae1a3698a88776dabde928829e438920`。环境块中 next_entry 为空，无 BootNext，两版共八个启动文件、菜单、drop-in 和环境块与交接一致。K 可手选回退。
- 系统根卷、sda1 上的 /data、ext4 挂载、两口网络、503 GiB 宿主内存和三个既有失败服务均已核对。时钟服务已启用，刚开机未报告 NTP 同步，RTC 与系统时钟按时区相符，计时使用单调时钟。原本地 registry 重启策略为 no，核对名称、镜像和持久卷后恢复该容器，三个 manifest 均与 K 一致。没有修改重启策略。
- 独立空 VM 的 API 为 12，EPT、标准预填、只读槽、ublk、cgroup v2 可用。仅这次能力探测的私有请求返回 ENOTTY。kvm、kvm_intel、ublk_drv 的 vermagic、srcversion 与加载版本一致。安装模块含签名后缀，签名前的字节及 ELF 构建标识与原机源码树构建产物一致。镜像和配置也与该目录中的实际产物逐字节一致。
- 以锁定的 6.19.9 源归档 `c16068a3af12e3943dee3b1eef57ca70229c069128bfa1184fb3f48b219d55bf` 为参照，逐个比对其中 92,202 个文件和链接。110 个 arch/x86/kvm、virt/kvm 和 include/uapi/linux/kvm* 项全部匹配。三处不同分别为 Documentation/.renames.txt、block/Kconfig.iosched、block/Makefile。构建树相对本机导入提交另有 ioctl-flexible 调度器及工具。调度器编为模块，本次未加载，两盘均用 mq-deadline。没有发现 IDAX 私有宿主依赖，不能将整个原机称为纯上游版。一次换核无法剥离内核配置、盘况和缓存历史的影响。
- [独立构建方法](../../../evaluation/setup/README.md#标准-kvm-候选)列出准备步骤。B 为 K 的同一 `ceba57ac…` 制品，显式 off。完整 O 仅换 Firecracker、guest kernel，并在隔离输出目录重编配套 file_rq.ko。模块只用于诊断，与 B 的文件摘要一致。基底、镜像、工具链、其余 10 项制品、交接、压实、RAM ZERO、FLUSH、`demand_batch=Y` 与恢复预算不变。实验不切换常规 C。
- 统一绑定 CPU 8 到 54 偶数、NUMA 0、schedutil、THP madvise，每台 2 vCPU 和 8 GiB，组内禁 swap，KSM 逐 VMM 不参与。每次 init 新建绝对批次，从独立 prepare 开始。正式回放核实首台启动前受管后备零驻留，禁止追踪与主动回收。

## 运行入口

私有回执位于本机 `/data/idax-standard-after-FmJcydC0`，K 位于 `/data/idax-standard-kvm-IHCqR5Uo`，均为 root 持有的 0700 目录。原始日志、地址、完整页、镜像和反馈仅在仓外。下例使用新的空目录，逐单元核查，不复用已运行目录。先按[构建说明](../../../evaluation/setup/README.md#标准-kvm-候选)核对制品和[宿主状态](../OPTIMIZATION.md#确认本次启动和-b)。

~~~bash
set -euo pipefail
R="$PWD/evaluation/run.sh"
K=/data/idax-standard-kvm-IHCqR5Uo
D=$(sudo -n mktemp -d /data/idax-standard-after-XXXXXXXX)
sudo -n mkdir "$D/meta" "$D/lock"
sudo -n cp "$K"/lock/{fixture,file_rq.ko} "$D/lock/"
module=IDAX_sandbox/build/opt19-next/file_rq/file_rq.ko
created=0
if [[ ! -e "$module" && ! -L "$module" ]]; then
    mkdir -p "${module%/*}"
    (set -o noclobber && sudo -n cat "$K/lock/file_rq.ko" > "$module")
    created=1
fi
echo "14690c3afd86c73e73c6d0da3eb9229987dc285563ec0d6b3bec0798d3013876  $module" | sha256sum -c -
sudo -n /usr/bin/python3 -B improvements/unpatched-host/scripts/capabilities.py stock | sudo -n tee "$D/host.json"
"$R" test
"$R" check
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
cell="$D/B-diag"
sudo -n "$R" init "$cell" --host-source off
sudo -n cp "$D/lock/fixture" "$cell/"
trace_stage() {
    local name=$1 action=$2
    shift 2
    "${pin[@]}" /usr/bin/python3 -B improvements/unpatched-host/scripts/trace.py \
        "$cell/$name-trace.json" "$R" "$action" "$cell" "$@"
}
trace_stage prepare prepare C django
sudo -n bash -ec 'cp "$1"/prepared-caches/idax-full/*/{preparation-cleanup.json,flush-audits.json,host-source.jsonl} "$1/"' _ "$cell"
trace_stage gate file-io gate C gate
trace_stage ept1 file-io ept-held C ept1
after() {
    sudo -n /usr/bin/python3 -Bu -m improvements.standard-kvm.scripts.after "$D" "$K" "$@"
}
after initial
~~~

[调度与核验](../scripts/after.py)对每个测试核对输入锁、打开的文件和映射，在检查通过后只清理本单元运行层与准备缓存。手工 B 诊断需逐项检查命令回执和读回后再继续。B 的三种微测与两张初测图只定位差距。单项筛选用 `after screen 名称 策略 --short`。去掉 `--short` 后先执行隔离检查，再做含保持映射的完整回收重读。不同版本的早期候选仅依回执复核，不能用最终构建冒充早期实现。

本批各目录为一次性回执，历史代码发生变化时用私有锁和制品摘要定位版本。完成首波单项验证及干净 L1 检查后才冻结定版。下面的 `after` 沿用上一节函数。先过小样检查，正式组使用全新制备，禁止复用筛选开销。

~~~bash
after prefix B-first B first
after prefix B-ruff-first B ruff-first
after prefix B-readers2 B readers
if (( created )); then
    sudo -n cmp "$K/lock/file_rq.ko" "$module"
    rm "$module"
fi
after screen off2 off --short
after screen both2 both
after prefix O-first both first
after screen long1 restore-both
after prefix long-first restore-both first
after prefix long-ruff-traced restore-both ruff-first
after prefix long-readers restore-both readers
~~~

- `first` 是 Xarray 全部 S1 前缀和四路首工具共 17 条。Ruff 对应 `ruff-first`，原 trunk1 工具、保存、退出，trunk2 恢复并执行原首工具。各自保留实际 WAIT 事件和零等待。额外设置 `--trace-fork --first-wave`，独立 ioctl 追踪覆盖准备和回放。
- `readers` 用同一 Xarray 前缀，仅设 `--trace-readers --first-wave`。父退出后恢复四路，三个瞬时观测均匹配的页框才可配对。工具外的探针安装、查询和首波计时分开。未对整图开启逐页追踪。
- 筛选与定版分开。先以 K/B guest 和新 VMM 检查已有 MMIO，再对新 guest 和 128 KiB 恢复顺序逐项比对。`screen` 的私有文件含建议范围和代次。对本文件的请求按三元组（绑定、代次、偏移）做集合交集。已完成页只代表该扫描已覆盖的偏移，不能据此认定每个建议都及时或每页都省去一次缺页。
- [嵌套内核](../../unpatched-host/results/MEASUREMENTS.md#原版-linux)用相同归档解到空目录，沿用原 `final.config`，olddefconfig 后逐字节不变。设 `KBUILD_BUILD_USER=idax KBUILD_BUILD_HOST=lab`，`make -j26 bzImage`。本次 `stock.bz` 的 SHA-256 为 `1666a0dad66871ea2dc6d3b2b266d2896b59a6dce2ca23d9a415c581f4ab730d`，配置为 `b21dba17e23f699cd8389779a2876ccb6e4010dccc20ecf93ec981556d910e09`。不使用宿主补丁脚本。L1 内核没有加载模块，诊断模块仅在 IDAX guest 内加载。QEMU 退出即释放独立测试盘。
- [定版执行器](../scripts/run.py)每轮先测三对微测，图顺序依次为 Xarray→Ruff、Ruff→Xarray、Xarray→Ruff，各项组内顺序为 B/O、O/B、B/O。初测数据在表中标成 B-initial。每个单元从 init 到核验及清理串行进行，入口检查输入或配置漂移，未完成或检查失败的目录不被跳过。

~~~bash
archive=/data/idax-standard-after-FmJcydC0
sudo -n cp "$archive"/meta/stock.{bz,config} "$D/meta/"
sudo -n bash -ec 'cd "$1/meta" && sha256sum -c -' _ "$D" <<'SHAS'
1666a0dad66871ea2dc6d3b2b266d2896b59a6dce2ca23d9a415c581f4ab730d  stock.bz
b21dba17e23f699cd8389779a2876ccb6e4010dccc20ecf93ec981556d910e09  stock.config
SHAS
sudo -n numactl --physcpubind="$(seq -s, 1 2 31)" --membind=1 \
  /usr/bin/python3 -Bu -m improvements.unpatched-host.scripts.stock \
  "$D/l1" "$D/meta/stock.bz" "$D/lock/fixture" --standard-kvm restore-both
after final restore-both long1
~~~

重编嵌套宿主时用构建输出的 `arch/x86/boot/bzImage` 和 `.config` 分别填入新批次的 `meta/stock.bz` 和 `meta/stock.config`。须核对配置不变，另记内核时间戳等造成的新镜像摘要。本批 O 有独立模块。B 的临时模块只在确认独占、没有其他任务引用时删除。以上命令按阶段执行，任何失败先保留回执并检查本单元清理状态。

## 离线复算

本机私有原始批次为 `/data/idax-standard-after-FmJcydC0`。initial.json 和 final.json 的 SHA-256 分别为 `c945072112c688921cd89b3c3817bf83f258d08e2e0eb56bcf35c7905bde7c30` 和 `a2860346167cc60fdda9ab838ec9fa7ba0459f584eb74acb5a00db7a6a37567d`。meta/receipts.sha256 本身的 SHA-256 为 `cb1f3a5717a39d6cd7dd59be5a22128dca7a07247e051d2a15a7baed6b7debbd`。lock 下保存初测和定版相对 K 的变更输入、旧筛选制品清单和差异内核。以仓库根作为工作目录。

定版 188 项输入在计时结束后仍逐项匹配，可从本批 lock/final 和 K 的 locked-inputs 还原。原脚本先导出 15 张表。随后接入[独立冷读试验](ACCEPTANCE.md#历史筛选资料)，修正首轮驱逐成功时的复算分支和 B-first 的历史兼容逻辑，补列诊断读窗时间。复算的 14 张表逐字节相同，diagnostics.csv 的全部原列逐值相同。交付版本的文件和结果见[第三步摘要](AFTER.sha256)。

~~~bash
set -euo pipefail
D=/data/idax-standard-after-FmJcydC0
K=/data/idax-standard-kvm-IHCqR5Uo
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$D"
sudo -n bash -ec 'cd "$1" && sha256sum --quiet -c meta/receipts.sha256' _ "$K"
out=$(sudo -n mktemp -d /data/idax-recalc-XXXXXXXX)
sudo -n /usr/bin/python3 -B -m improvements.standard-kvm.scripts.compare "$D" "$K" "$out/tables"
sudo -n diff -rq improvements/standard-kvm/results/after "$out/tables"
sudo -n rm -r "$out/tables"
sudo -n rmdir "$out"
~~~

原 [K 的 SHA256SUMS](SHA256SUMS) 属于换核时点。旧脚本和新的运行入口不同，保留原锁。独立核对 K 的 178 项摘要与八张原表时，按下例复原旧目录，补齐锁外但被导入的依赖，不改变工作树或原归档。

~~~bash
sudo -n bash -ec '
d=$(mktemp -d /data/idax-recalc-k-XXXXXXXX)
mkdir "$d/view"
cp -r "$1"/locked-inputs/. "$d/view"
cp -r "$1"/delivery/. "$d/view"
ln -s "$PWD/IDAX_sandbox/config" "$d/view/IDAX_sandbox/config"
ln -s "$PWD/evaluation/workloads/tasks" "$d/view/evaluation/workloads/tasks"
cp IDAX_sandbox/scripts/prepare.py "$d/view/IDAX_sandbox/scripts/"
for f in improvements/unpatched-host/scripts/*.py; do
    if [[ ! -e "$d/view/$f" ]]; then cp "$f" "$d/view/$f"; fi
done
(
  cd "$d/view"
  sha256sum --quiet -c improvements/standard-kvm/results/SHA256SUMS
  /usr/bin/python3 -B -m improvements.standard-kvm.scripts.report "$1" "$d/tables"
  for f in "$d"/tables/*.csv; do cmp "$f" "improvements/standard-kvm/results/${f##*/}"; done
)
rm -r "$d/view" "$d/tables"
rmdir "$d"
' _ "$K"
~~~
