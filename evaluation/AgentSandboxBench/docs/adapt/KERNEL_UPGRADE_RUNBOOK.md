# 内核更换与构建操作手册（Host + Guest 6.19.9 独立步骤）

> **2026-12-09 本机执行记录**：Guest 与 Host 已完成构建和虚拟机冒烟；物理机 `6.19.9-idax-asb-host` 的 A.4、IDAX counters ioctl 及新 Host 上的实际 Guest 启动复验通过。按用户明确要求，A.5 已将新内核设为持久默认；旧 `6.19.9+` 的镜像、initramfs、模块及菜单完整保留供手动回退。实际产物、指纹、驱动、服务报错及操作历史见 [KERNEL_BUILD_STATUS.md](KERNEL_BUILD_STATUS.md)。

> **文档定位**：本手册将 **物理机宿主机（Host）内核更换** 与 **Firecracker 客户机（Guest）统一 `6.19.9` 内核构建** 从平台软件开发计划中**完全拆离**，并为每一步明确标注执行角色：
> - **`[Codex 可自动执行]`**：纯用户态探测、配置生成、内核编译、构建校验与 Guest 冒烟，**不修改宿主机 `/boot` / GRUB，不触发重启**，Codex 可一路连续跑完。
> - **`[人工确认执行 — Codex 必须停在此处等待]`**：涉及 `sudo modules_install / install / update-grub / grub-reboot / reboot` 的宿主机切换步骤。**Codex 执行到此处必须停止并汇报编译产物与验收摘要，等待人工确认并手动敲完安装与重启命令后，再继续重启后的自检。**
> - **`[验收通过且用户已授权长期默认后执行]`**：A.5 将实际验证通过的新内核设为持久默认，保留旧内核手动回退；已有明确授权时可由 Codex 执行，无需再次确认，也无需再次重启。
>
> **是否必须重启？**
> - **Guest 内核（Firecracker `vmlinux`）**：**不需要重启物理机**，全程 `[Codex 可自动执行]`。
> - **Host 内核（物理机直跑 `KVM_IDAX_SOURCE`）**：升级前宿主机 `6.19.9+` 的 counters ioctl 返回 `ENOTTY`，切换到支持该接口的新内核 **需要重启 1 次物理机**；本机此次重启及验收已完成。
> - **零重启替代方案（可选）**：若物理机当前不便重启，可直接跳至 **Part D（零重启扩容 L1 KVM 方案）**，全程无需更换宿主机内核。

---

## 0. `[Codex 可自动执行]` 更换前现状核查

Codex 开始任何构建前，先执行只读探测并输出结构化状态摘要：

```bash
set -euo pipefail
uname -a
# 1. 检查内核源码与 IDAX_sandbox 已有编译产物
ls -lh /home/shao/IncrementalDAX/IDAX_sandbox/vendor/linux/Makefile \
       /home/shao/IncrementalDAX/IDAX_sandbox/build/kernel/vmlinux 2>/dev/null || true

# 2. 检查当前宿主机设备、模块与是否已含 KVM_IDAX_SOURCE
ls -l /dev/kvm /dev/ublk-control /sys/kernel/mm/ksm/run /sys/fs/cgroup/cgroup.controllers 2>/dev/null || true
lsmod | grep -E "kvm|ublk" || true
# KVM 可以内建；缺少 kvm.ko 或 lsmod 行不能证明接口缺失。
# 仅在本次新建的空 VM 上读取 counters，退出时关闭所有 fd。
python3 - <<'PY'
import array, contextlib, errno, fcntl, os
try:
    with contextlib.ExitStack() as cleanup:
        fd = os.open('/dev/kvm', os.O_RDWR | os.O_CLOEXEC)
        cleanup.callback(os.close, fd)
        assert fcntl.ioctl(fd, 0xae00, 0) == 12
        vm = fcntl.ioctl(fd, 0xae01, 0)
        cleanup.callback(os.close, vm)
        args = array.array('Q', [0, 0, 0, 0, 5])
        assert args.itemsize == 8
        request = (1 << 30) | (len(args) * args.itemsize << 16) | (0xae << 8) | 0xe1
        fcntl.ioctl(vm, request, args, True)
        print('HOST_KVM_IDAX=supported', list(args))
except OSError as exc:
    status = 'missing' if exc.errno == errno.ENOTTY else 'probe_error'
    print(f'HOST_KVM_IDAX={status}: {exc}')
PY

# 3. 定位当前物理机正在运行的内核基底 .config（用于 Part A，保留物理机驱动）
for candidate in "/boot/config-$(uname -r)" "/lib/modules/$(uname -r)/build/.config" /proc/config.gz; do
    if [[ -r "$candidate" ]]; then
        echo "FOUND_HOST_CONFIG=$candidate"
    fi
done

# 4. 检查 /boot 剩余空间（至少 >= 1 GiB）
df -h /boot 2>/dev/null || true
```

> **分支判断**：
> - 先执行 **Part B（Guest `6.19.9` 内核，无需重启，100% 自动）**；
> - 若决定物理机直跑且 `HOST_KVM_IDAX=missing`，继续执行 **Part A 的 A.1 → A.2（仅编译，不安装）**，随后在 **A.3 门禁处暂停等待人工确认**；
> - 若选择零重启方案，跳过 Part A，直接执行 **Part D**。

---

## Part B：`[Codex 可自动执行]` 构建统一 Firecracker Guest `6.19.9` 内核（无需重启）

> **目的**：当前 `IDAX_sandbox/config/guest.config` 第 31 行关闭了 DAMON（`# CONFIG_DAMON is not set`）。重编独立输出目录 `build/kernel-asb-guest/vmlinux` 开启 `CONFIG_DAMON_RECLAIM=y`（`boot_args` 默认维持 `damon_reclaim.enabled=N`），确保所有 Baseline（`overlaybd-preserve` / `overlaybd-damon` / `overlaybd-ksm` / `idax-static-base` / `idax-full`）共用**同一份 `6.19.9` Guest 内核**。

### B.1 `[Codex 可自动执行]` 创建独立 DAMON 叠加配置并编译 `vmlinux`

1. 新建 `/home/shao/IncrementalDAX/IDAX_sandbox/config/guest-asb.config`（不修改原 `guest.config`）：

```ini
# Merge on top of IDAX_sandbox/config/guest.config for unified ASB + IDAX evaluation
CONFIG_DAMON=y
CONFIG_DAMON_VADDR=y
CONFIG_DAMON_PADDR=y
CONFIG_DAMON_SYSFS=y
CONFIG_DAMON_RECLAIM=y
CONFIG_LOCALVERSION="-idax-asb-guest"
```

2. 在独立目录 `IDAX_sandbox/build/kernel-asb-guest` 中编译并校验（不覆盖原 `build/kernel/vmlinux`）：

```bash
set -euo pipefail
source /home/shao/IncrementalDAX/IDAX_sandbox/scripts/env.sh
KSRC="$IDAX_SANDBOX_ROOT/vendor/linux"
KOUT="$IDAX_SANDBOX_ROOT/build/kernel-asb-guest"

test "$(make -s -C "$KSRC" kernelversion)" = "6.19.9"
mkdir -p "$KOUT"
cp "$IDAX_SANDBOX_ROOT/build/kernel/.config" "$KOUT/.config"

"$KSRC/scripts/kconfig/merge_config.sh" -m -O "$KOUT" \
    "$KOUT/.config" \
    "$IDAX_SANDBOX_ROOT/config/guest.config" \
    "$IDAX_SANDBOX_ROOT/config/guest-asb.config"

make -s -C "$KSRC" O="$KOUT" LOCALVERSION= olddefconfig

# 强制核验 IDAX + DAMON + 观测必选项均为 =y
for opt in \
    VIRTIO_MMIO VIRTIO_VSOCKETS SERIAL_8250_CONSOLE EXT4_FS \
    VIRTIO_BALLOON PAGE_REPORTING ZONE_DEVICE PROC_PAGE_MONITOR \
    DAMON DAMON_PADDR DAMON_RECLAIM; do
    rg -qx "CONFIG_${opt}=y" "$KOUT/.config"
done

make -C "$KSRC" O="$KOUT" LOCALVERSION= -j"${IDAX_BUILD_JOBS:-16}" vmlinux
KREL="$(make -s -C "$KSRC" O="$KOUT" LOCALVERSION= kernelrelease)"
echo "GUEST_KERNEL_RELEASE=$KREL"
sha256sum "$KOUT/vmlinux" > "$KOUT/vmlinux.sha256"
cat "$KOUT/vmlinux.sha256"
```

### B.2 `[Codex 可自动执行]` Guest 内核交付验收与指纹记录

- 核验产物 `IDAX_sandbox/build/kernel-asb-guest/vmlinux` 存在且为 ELF 可执行镜像；
- 若当前环境允许启动测试沙箱（或在既有 L1 中），使用新 `vmlinux`（`boot_args` 含 `damon_reclaim.enabled=N`）验证：
  1. `uname -r` 返回 `6.19.9-idax-asb-guest`；
  2. `/sys/module/damon_reclaim/parameters/enabled` 默认为 `N`、`kdamond_pid == -1`；
  3. 写入 `Y` 后 `kdamond_pid > 0`，写回 `N` 后恢复 `-1`；
- 将 `guest_kernel_path`、`kernelrelease` 与 `sha256` 写入 `evaluation/AgentSandboxBench/configs/kernel-profile.json`。

> **可选增强 B-Diag（`/proc/asb_pagecache` 前向移植）**：仅当后续需要逐页事件流追踪时，才将 `evaluation/AgentSandboxBench/patches/agentenv-cache-metadata/`（12 文件、~630 行）适配 Linux `6.19.9` `folio` API 并独立输出至 `build/kernel-asb-guest-diag/vmlinux`。**B-Core 已完全足够支撑主 Evaluation，不建议在首轮强行移植。**

---

## Part A：物理机宿主机（Host）`6.19.9` 内核构建与更换（需要重启 1 次）

> **安全铁律**：`IDAX_sandbox/scripts/build-host.sh` 面向 L1 嵌套 QEMU 虚拟机（仅含 virtio 驱动，不含物理机 NVMe / RAID / 网卡驱动）。物理机构建**严禁直接使用 L1 `.config`**，必须以当前物理机可正常启动的内核 `.config` 为基底！

### A.1 `[Codex 可自动执行]` 生成物理机基底配置并核对关键驱动

```bash
set -euo pipefail
REPO=/home/shao/IncrementalDAX
KSRC="$REPO/IDAX_sandbox/vendor/linux"
KOUT="$REPO/IDAX_sandbox/build/kernel-baremetal-host"

# 1. 确认源码树版本与 KVM_IDAX_SOURCE 补丁已就绪
test "$(make -s -C "$KSRC" kernelversion)" = "6.19.9"
grep -rn "KVM_IDAX_SOURCE" "$KSRC/arch/x86/kvm/x86.c"

mkdir -p "$KOUT"
# 2. 按优先级拷贝物理机真实基底配置（若全部找不到，必须停止并向人工索要物理机 .config，严禁瞎猜！）
if [[ -r "/boot/config-$(uname -r)" ]]; then
    cp "/boot/config-$(uname -r)" "$KOUT/.config"
elif [[ -r "/lib/modules/$(uname -r)/build/.config" ]]; then
    cp "/lib/modules/$(uname -r)/build/.config" "$KOUT/.config"
elif [[ -r /proc/config.gz ]]; then
    zcat /proc/config.gz > "$KOUT/.config"
else
    # 回退检查 /boot 下同架构最新发行版内核配置
    LATEST_CFG="$(ls -t /boot/config-* 2>/dev/null | head -n 1 || true)"
    if [[ -n "$LATEST_CFG" && -r "$LATEST_CFG" ]]; then
        echo "USING_FALLBACK_BOOT_CONFIG=$LATEST_CFG"
        cp "$LATEST_CFG" "$KOUT/.config"
    else
        echo "BLOCKED: cannot read any host kernel .config; ask operator to provide one." >&2
        exit 2
    fi
fi

# 3. 清理发行版签名证书路径并设置清晰 LOCALVERSION
"$KSRC/scripts/config" --file "$KOUT/.config" \
    --set-str SYSTEM_TRUSTED_KEYS "" \
    --set-str SYSTEM_REVOCATION_KEYS "" \
    --disable DEBUG_INFO_BTF_MODULES \
    --set-str LOCALVERSION "-idax-asb-host"

# 4. 开启 IDAX + AgentENV + AgentSandboxBench 所需全部宿主机子系统
for opt in \
    KVM KVM_INTEL BLK_DEV_UBLK KSM \
    OVERLAY_FS EXT4_FS TUN VETH BRIDGE BRIDGE_NETFILTER NET_NS \
    NF_TABLES NF_TABLES_INET NF_TABLES_NETDEV NF_CONNTRACK NF_NAT \
    NETFILTER_XTABLES IP_NF_IPTABLES IP_NF_IPTABLES_LEGACY IP_NF_NAT IP_NF_FILTER \
    CGROUPS MEMCG CGROUP_PIDS CGROUP_BPF BPF_SYSCALL PSI \
    PROC_PAGE_MONITOR IKCONFIG IKCONFIG_PROC; do
    "$KSRC/scripts/config" --file "$KOUT/.config" --enable "$opt"
done

make -s -C "$KSRC" O="$KOUT" LOCALVERSION= olddefconfig
```

### A.2 `[Codex 可自动执行]` 编译宿主机内核镜像与模块（仅写项目 `build/` 目录）

```bash
set -euo pipefail
REPO=/home/shao/IncrementalDAX
KSRC="$REPO/IDAX_sandbox/vendor/linux"
KOUT="$REPO/IDAX_sandbox/build/kernel-baremetal-host"

make -C "$KSRC" O="$KOUT" LOCALVERSION= -j"$(nproc)" bzImage modules

KREL="$(make -s -C "$KSRC" O="$KOUT" LOCALVERSION= kernelrelease)"
echo "HOST_KERNEL_RELEASE=$KREL"
ls -lh "$KOUT/arch/x86/boot/bzImage"
sha256sum "$KOUT/arch/x86/boot/bzImage" > "$KOUT/bzImage.sha256"

# 核验编出的内核/KVM 已含 KVM_IDAX_SOURCE 且保留关键存储/网络驱动（如 nvme/ahci/ext4）
grep -E "CONFIG_(KVM|KVM_INTEL|BLK_DEV_UBLK|KSM|BLK_DEV_NVME|EXT4_FS)=" "$KOUT/.config"
```

---

### 🛑 A.3 `[人工确认执行 — Codex 必须停在此处等待确认]` 安装、安全试启与重启

> **Codex 停止门禁**：完成 Part B 与 A.1–A.2 后，Codex **必须在此处停止**，向操作员输出：
> 1. Guest `vmlinux` 路径、版本号与 SHA256；
> 2. Host `bzImage` 路径、版本号、`CONFIG_*` 核验结果及基底配置来源；
> 3. 下方待人工复制执行的安装与 `grub-reboot` 命令。
> **严禁 Codex 自行执行 `modules_install`、`install`、`update-grub` 或 `reboot`。**

操作员确认当前物理机无其他同事的关键运行中任务、且关键存储/网卡驱动配置无误后，手动执行。本机须先按 [交付记录](KERNEL_BUILD_STATUS.md) 满足空间门槛、固定旧内核持久默认并核验生成菜单；以下仅为通用流程，不能跳过该前置步骤：

```bash
set -euo pipefail
REPO=/home/shao/IncrementalDAX
KSRC="$REPO/IDAX_sandbox/vendor/linux"
KOUT="$REPO/IDAX_sandbox/build/kernel-baremetal-host"
KREL="$(make -s -C "$KSRC" O="$KOUT" LOCALVERSION= kernelrelease)"

# 1. 安装模块与内核镜像（不删除旧内核，保留完整回滚项）
sudo make -C "$KSRC" O="$KOUT" LOCALVERSION= INSTALL_MOD_STRIP=1 modules_install
sudo make -C "$KSRC" O="$KOUT" LOCALVERSION= install
sudo update-initramfs -c -k "$KREL" 2>/dev/null || sudo dracut --force "/boot/initramfs-${KREL}.img" "$KREL"
sudo update-grub

# 2. 查看新内核在 GRUB 中的精确 menuentry 名称
awk -F"'" '/menuentry / || /submenu / {print $2}' /boot/grub/grub.cfg

# 3. 使用 grub-reboot 仅一次性试启新内核；持久默认必须已固定为旧内核
# 请将下方引号内替换为上面输出的确切菜单路径：
sudo grub-reboot "Advanced options for Ubuntu>Ubuntu, with Linux ${KREL}"

# 4. 手动重启物理机
sudo reboot
```

---

### A.4 `[Codex 可自动执行 — 物理机重启恢复后运行]` 重启后门禁自检

物理机重启上线后，交回 Codex 执行以下门禁验证（全部 PASS 后即可开展物理机直跑 Evaluation）。仅在 ublk 设备缺失时尝试加载模块；KSM 检查 root 写权限，不更改其开关。IDAX 在本次新建的空 VM 上只读查询 counters，随后关闭 VM：

```bash
set -euo pipefail
test "$(uname -r)" = "6.19.9-idax-asb-host"
test -c /dev/kvm
if ! test -c /dev/ublk-control; then
    sudo modprobe ublk_drv
fi
test -c /dev/ublk-control
sudo test -w /sys/kernel/mm/ksm/run
grep -qw "memory" /sys/fs/cgroup/cgroup.controllers

python3 - <<'PY'
import array, contextlib, fcntl, os
with contextlib.ExitStack() as cleanup:
    fd = os.open('/dev/kvm', os.O_RDWR | os.O_CLOEXEC)
    cleanup.callback(os.close, fd)
    assert fcntl.ioctl(fd, 0xae00, 0) == 12
    vm = fcntl.ioctl(fd, 0xae01, 0)
    cleanup.callback(os.close, vm)
    args = array.array('Q', [0, 0, 0, 0, 5])
    assert args.itemsize == 8
    # x86-64 _IOW(KVMIO, 0xe1, struct { u64 index, generation, gpa, size, flags; })
    request = (1 << 30) | (len(args) * args.itemsize << 16) | (0xae << 8) | 0xe1
    fcntl.ioctl(vm, request, args, True)
    assert list(args) == [0, 0, 0, 0, 0], list(args)
    print("KVM_API=PASS KVM_IDAX_SOURCE_COUNTERS=PASS", list(args))
PY
```

同时核验已安装镜像与配置指纹、根盘及网卡驱动、`grub-editenv` 的 `next_entry` 已消耗，并记录持久默认。初次试启验收时默认仍为旧内核；完成 A.5 后应为新内核。内核错误和失败服务应单独归档；A.4 通过不代表所有系统服务无告警。本机实际验收结果见[交付记录](KERNEL_BUILD_STATUS.md)。

### A.5 `[验收通过且用户已授权长期默认后执行]` 固定新内核，保留手动回退

用户要求“验证通过后设为长期默认”即包含本步骤授权。本机已完成 A.4 复验及新 Host 上的 Firecracker Guest 启动，并完成默认切换；以下记录操作方法。

先核实新旧内核的镜像、initramfs、模块与精确菜单均存在，备份 `/etc/default/grub.d/99-asb-known-good.cfg`、`/boot/grub/grub.cfg` 和 `/boot/grub/grubenv` 到独立目录。将该 drop-in 更新为：

```bash
GRUB_DEFAULT="Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9-idax-asb-host"
GRUB_SAVEDEFAULT=false
```

随后生成并核验配置；若生成或检查失败，恢复备份的 drop-in 和 `grub.cfg` 后停止切换。不得删除旧内核或覆盖其 initramfs、模块。

```bash
set -euo pipefail
sudo update-grub
sudo grub-script-check /boot/grub/grub.cfg
sudo grep -F 'set default="Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9-idax-asb-host"' /boot/grub/grub.cfg
sudo grep -F "menuentry 'Ubuntu, with Linux 6.19.9-idax-asb-host'" /boot/grub/grub.cfg
sudo grep -F "menuentry 'Ubuntu, with Linux 6.19.9+'" /boot/grub/grub.cfg
test -s /boot/vmlinuz-6.19.9+
test -s /boot/initrd.img-6.19.9+
test -d /lib/modules/6.19.9+
sudo grub-editenv /boot/grub/grubenv list
```

确认 `next_entry` 为空或不存在，生成菜单确实引用对应版本的镜像/initramfs，并对比变更前后的启动文件 SHA256。当前已运行通过验证的新内核，因此默认配置切换不需要再重启。后续普通重启默认选新内核；手动选择旧内核不会改变持久默认。

---

## Part C：快速回滚清单

- **A.3 一次性试启期间**：持久默认固定到旧内核、旧 initramfs 可用，且 `next_entry` 被正常消费时，再次启动会回到旧内核。位置索引（如 `1>0`）随安装可能漂移，不能据此保证回退。
- **A.5 长期默认切换后**：普通重启仍选新内核。需要回退时，在物理/带外控制台选择 **Advanced options for Ubuntu → Ubuntu, with Linux 6.19.9+**。若要将旧内核重新设为持久默认，再将上述 drop-in 的精确菜单路径改回旧版本，执行 `update-grub` 与语法/菜单核验。
- **Guest 内核回滚**：原 `IDAX_sandbox/build/kernel/vmlinux`（`6.19.9-idax-firecracker`）与 `AgentSandboxBench` 旧 `6.1.175` 镜像均未被覆盖，只需改 `configs/kernel-profile.json` 中的 `guest_kernel_path` 即可瞬切回退。

---

## Part D：零重启替代方案（若暂不方便重启物理机）

若物理机当前不允许重启，**完全可以跳过 Part A**，仅执行 **Part B** 构建统一 Guest `vmlinux`，并采用以下零重启过渡路径：
- 继续使用 `IDAX_sandbox/scripts/lab.py` 拉起已自带 `6.19.9-idax-firecracker-host` 的嵌套 L1 KVM；
- 为 `lab.py` 增加可配置内存参数（例如 `--l1-memory-gib 64` 或 `128`，宿主机具备 `503 GiB RAM`），突破原有 `24 GiB` L1 限制，在 L1 内运行 `AgentSandboxBench` 的统一调度、观测与内存墙饱和密度实验；
- 待物理机维护窗口到来时，再执行 Part A.3 重启切至物理机直跑复验最终论文数据。
