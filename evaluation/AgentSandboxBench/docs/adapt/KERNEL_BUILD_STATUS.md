# 6.19.9 内核交付、物理机验收与长期默认

2026-12-09：已完成 [KERNEL_UPGRADE_RUNBOOK.md](KERNEL_UPGRADE_RUNBOOK.md) 的 Part B 与 A.1–A.5。当前物理机运行 `6.19.9-idax-asb-host`；物理机接口复验和新 Host 上的 Firecracker Guest 实际启动均通过。按用户明确要求，已将该新内核设为持久 GRUB 默认，保留旧 `6.19.9+` 的镜像、initramfs、模块和菜单供手动回退。三个系统服务的独立报错见下文，不将内核验收通过等同于整机无告警。

## 产物与验收

路径均以 `/home/shao/IncrementalDAX/` 为根目录。

| 项目 | Guest | Host |
| --- | --- | --- |
| 镜像 | `IDAX_sandbox/build/kernel-asb-guest/vmlinux` | `IDAX_sandbox/build/kernel-baremetal-host/arch/x86/boot/bzImage` |
| 版本 | `6.19.9-idax-asb-guest` | `6.19.9-idax-asb-host` |
| SHA256 | `125992f97999997b6140ec60b073c6badbea490c85137be684c50dd566c36f53` | `9983dfc69e6d0cc6dc041f3fd0c6119cd1fe45b1cb1d3b8232c64b627255d342` |
| 配置 SHA256 | `9232cbbb798ebda1867c602ccb9358abdb3eca1884cb34166526a65d3cbe7694` | `a4207cebb3ced87c822aeb2b124119f04ee9d8ad939bc08793dfe522854544e9` |
| 构建 | ELF x86-64，约 42 MiB | bzImage 约 17 MiB，完整生成 6,710 个可安装模块 |
| 启动验收 | Firecracker，1 vCPU / 1 GiB；在新物理机 Host 上复验通过 | 独立 QEMU / nested KVM，2 vCPU / 2 GiB；物理机 A.4 通过，A.5 已设为长期默认 |

Guest 已验证精确版本、DAMON sysfs，以及 `enabled/kdamond_pid` 的 `N/-1 → Y/54 → N/-1` 完整切换。启动参数包含 `damon_reclaim.enabled=N`。`IDAX`、`PAGE_REPORTING`、`ZONE_DEVICE`、`PROC_PAGE_MONITOR`、DAMON 的 VADDR/PADDR/SYSFS/RECLAIM 全部为 `y`。未移植可选 B-Diag，`/proc/asb_pagecache` 不可用。

Host 使用真实物理机 `/boot/config-6.19.9+` 为基底，其 SHA256 为 `5346f2283d2477896a5d60c0a310f5fbb9268fc3655cea27a5be6518639844cc`。基底副本、完整差异分别保存在 Host 输出目录的 `host-base.config` 与 `config.diff`。关键核验如下：

| 配置/接口 | 结果 |
| --- | --- |
| `KVM` / `KVM_INTEL` / `BLK_DEV_UBLK` / `KSM` | 全部 `y`，KVM 与 ublk 为内建 |
| cgroup / MEMCG / PIDS / BPF / PSI / PROC_PAGE_MONITOR | runbook 所列选项全部 `y` |
| overlay / bridge / veth / tun / netns / netfilter | runbook 所列选项全部 `y` |
| PERC H755 存储控制器 `MEGARAID_SAS` | `m`，模块已生成且 vermagic 匹配新版本 |
| `SATA_AHCI` / `BLK_DEV_NVME` | `m`，模块版本匹配 |
| 根盘 LVM `BLK_DEV_DM` / `BLK_DEV_SD` / `EXT4_FS` | 全部 `y` |
| Broadcom `TIGON3` / Intel E810 `ICE` | `m`，模块版本匹配 |
| `EFI` / `EFI_PARTITION` | 全部 `y`；当前 Secure Boot disabled |
| 新 Host 内核运行时 KVM API | `12` |
| 新 Host 内核 `KVM_IDAX_SOURCE` | 临时 VM 上 flags=5 只读 counters ioctl 成功，返回五个零 |
| 新 Host 内核 ublk / KSM / cgroup memory | 冒烟通过 |

升级前物理机 `6.19.9+` 的同一 IDAX counters ioctl 返回 `ENOTTY`。本次物理机重启后已在新建临时 VM 上再次验证该接口成功；构建期虚拟机冒烟和物理机 A.4 分别保留证据。

两处构建命令适配：源树包含既有 IDAX 改动，默认版本会追加 `-dirty`，因此最终编译、版本查询和安装命令均显式传入 `LOCALVERSION=`；6.19 的 `IP_NF_IPTABLES_LEGACY` 必须设为 `y`，否则 `IP_NF_FILTER` / `IP_NF_NAT` 会被依赖降为 `m`。保留原物理驱动，没有使用 L1 的简化配置。

## 证据与复现

能力及指纹入口为 [configs/kernel-profile.json](../../configs/kernel-profile.json)。独立 Guest 叠加片段是 `IDAX_sandbox/config/guest-asb.config`，原 `guest.config` 和原 Guest/Host 构建目录保持不变。

两个新输出目录均保留 `build.log`、`build-release.log`、`kernelrelease`、镜像的 `.sha256` 文件，以及 `smoke/console.log` / `smoke/result.json`。Host 另保留 `validation.json`、`build-provenance.json`、`running-host-kvm.json`、`modules.order`。其中 `running-host-kvm.json` 是升级前旧物理机的探测，`smoke/result.json` 是构建期 nested KVM 冒烟；首次物理机验收保留 `post-reboot/validation.json`、`post-reboot/commands.json` 和 `post-reboot/verify.py`。该脚本对应持久默认仍为旧内核的 A.4 阶段；切换默认后的证据另存 A.5 目录，不覆盖历史结果。Guest 使用 Firecracker 启动后内核完成 PASS 并 halt；随后仅终止该次 owned Firecracker。Host 冒烟 VM 自行重启退出，未遗留 VMM。

源码目录为 `IDAX_sandbox/vendor/linux`，基础 Git HEAD 为 `4a2b0ed2ac7abe9743e1559d212075a0ebac96b3`，既有 tracked diff 的 SHA256 为 `2bdc19c9f63d234f38118c29aa61aac21ca8daa7828679a8713893babef6bd25`。这记录的是带有 IDAX 补丁的本地源码，未改动其源文件。

```bash
# 仅重建已有配置；不会安装或重启。
REPO=/home/shao/IncrementalDAX
KSRC="$REPO/IDAX_sandbox/vendor/linux"
make -C "$KSRC" O="$REPO/IDAX_sandbox/build/kernel-asb-guest" LOCALVERSION= -j16 vmlinux
make -C "$KSRC" O="$REPO/IDAX_sandbox/build/kernel-baremetal-host" LOCALVERSION= -j32 bzImage modules
```

## A.3：安装与一次性试启记录（已完成）

安装前发现并处理了两个事项：

1. 安装前 `/boot` 可用 `1,038,221,312` 字节，约 990 MiB，低于 runbook 的 1 GiB 门槛，差约 34 MiB。操作员处理空间后完成安装；目前 `/boot` 的旧 `6.8.0-151-generic` 已移除，保留 `6.19.9+`、`6.8.0-155-generic` 和新内核各自的镜像及 initramfs。安装后的空间不再按安装前门槛重复判定。
2. 原 `GRUB_DEFAULT="1>0"` 会随菜单顺序变化。已通过 `/etc/default/grub.d/99-asb-known-good.cfg` 将持久默认固定为旧内核精确路径，并核实生成的 `grub.cfg`。操作员完成至 `grub-script-check` 后，按其明确授权继续验证镜像、菜单、initramfs 内的 `megaraid_sas` 和 LVM，再设置一次性新内核启动项；最后由操作员重启。

以下保留 A.3 的操作命令供追溯，本次安装与重启已经完成。再次安装时仍须检查维护窗口、空间、驱动和实际菜单，不将本段作为无人值守脚本运行。

```bash
set -euo pipefail
REPO=/home/shao/IncrementalDAX
KSRC="$REPO/IDAX_sandbox/vendor/linux"
KOUT="$REPO/IDAX_sandbox/build/kernel-baremetal-host"
KREL="$(cat "$KOUT/kernelrelease")"
test "$KREL" = 6.19.9-idax-asb-host
sha256sum -c "$KOUT/bzImage.sha256"
test "$(df -B1 --output=avail /boot | tail -n 1)" -ge 1073741824

# 固定已验证的旧内核为持久默认，避免新内核安装改变菜单索引。
old_entry='Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+'
new_entry="Advanced options for Ubuntu>Ubuntu, with Linux ${KREL}"
sudo cp -a /etc/default/grub "$KOUT/grub-default.before-asb"
sudo cp -a /boot/grub/grub.cfg "$KOUT/grub.before-asb.cfg"
test ! -e /etc/default/grub.d/99-asb-known-good.cfg
printf 'GRUB_DEFAULT="%s"\nGRUB_SAVEDEFAULT=false\n' "$old_entry" \
  | sudo tee /etc/default/grub.d/99-asb-known-good.cfg

# 安装新版本，保留旧内核和旧模块。
sudo make -C "$KSRC" O="$KOUT" LOCALVERSION= INSTALL_MOD_STRIP=1 modules_install
sudo make -C "$KSRC" O="$KOUT" LOCALVERSION= install
if test -s "/boot/initrd.img-${KREL}"; then
    sudo update-initramfs -u -k "$KREL"
else
    sudo update-initramfs -c -k "$KREL"
fi
sudo update-grub
sudo grub-script-check /boot/grub/grub.cfg

# 核验菜单、持久默认，以及根盘 RAID 驱动确实进入 initramfs。
sudo awk -F"'" '/menuentry / || /submenu / {print $2}' /boot/grub/grub.cfg
sudo grep -F "menuentry 'Ubuntu, with Linux 6.19.9+'" /boot/grub/grub.cfg
sudo grep -F "menuentry 'Ubuntu, with Linux ${KREL}'" /boot/grub/grub.cfg
sudo grep -F "set default=\"${old_entry}\"" /boot/grub/grub.cfg
sudo lsinitramfs "/boot/initrd.img-${KREL}" > "$KOUT/initramfs-files.txt"
grep -E '/megaraid_sas\.ko(\.(zst|xz|gz))?$' "$KOUT/initramfs-files.txt"
grep -E '(^|/)sbin/lvm$' "$KOUT/initramfs-files.txt"
grep -E '(^|/)lib/udev/rules.d/69-lvm.rules$' "$KOUT/initramfs-files.txt"

# 若菜单名与上面的 new_entry 不一致，先按实际输出修正，勿继续重启。
sudo grub-reboot "$new_entry"
sudo grub-editenv /boot/grub/grubenv list
```

当时已核验 `next_entry` 指向新内核、持久默认仍为旧内核；操作员随后执行了物理机重启：

```bash
sudo reboot
```

## A.4：物理机重启验收（已通过）

2026-12-09（Asia/Shanghai），本次启动 ID 为 `2ea6177f-663d-4c90-8438-d699534376d5`。首次 A.4 的 `post-reboot/validation.json` 中 31 项检查全部通过；下表记录切换持久默认前的状态：

| 核验 | 实测结果 |
| --- | --- |
| 实际内核及启动参数 | `6.19.9-idax-asb-host`；`BOOT_IMAGE=/vmlinuz-6.19.9-idax-asb-host` |
| 镜像与配置指纹 | 已安装镜像匹配交付 SHA256；`/boot/config-*` 与运行中 `/proc/config.gz` 解压内容均匹配交付配置 SHA256 |
| KVM / IDAX | 普通 `shao` 用户可打开 `/dev/kvm`；API `12`；新建临时 VM 的 flags=5 counters ioctl 成功，五个计数均为零，随后关闭 VM/fd |
| ublk / KSM / cgroup | `/dev/ublk-control` 存在；KSM 控制以 root 可写，当前 `run=1`；cgroup v2 有 `memory` 控制器 |
| 根盘与存储 | LVM 根卷以 ext4 可读写挂载；PERC H755 绑定 `megaraid_sas`；两组 SATA 控制器绑定 `ahci` |
| 网卡 | 两组 Broadcom/Intel 端口分别绑定 `tg3`/`ice`；主网卡 `eno8303` 为 UP、配置完成且有全局 IPv4 |
| 模块版本与配置 | `megaraid_sas`、`ahci`、`nvme`、`tg3`、`ice` vermagic 匹配新内核；所需内建能力和物理驱动配置全部匹配 |
| GRUB 回退 | 语法检查通过；`next_entry=` 已清空；持久默认仍精确指向旧 `6.19.9+`，其镜像及 initramfs 存在 |
| 内核 taint | `0` |

修订后的 runbook 预检探针与 A.4 命令均在本机执行通过；profile 与物理机/历史冒烟证据的一致性检查、仓库卫生检查和 `git diff --check` 通过。卫生检查仍报告已确认的 162 个脚本及三个保留孤立组件；本轮仅修改文档和 profile，没有重复运行已通过的 217 项离线测试。

这完成了物理机 Evaluation 的内核门禁。用户随后明确要求将通过验证的新内核设为长期默认，已完成下方 A.5；尚未在新物理机内核上全量重跑 13 个 workload。

系统健康检查另记录三项失败服务：

- `cxl-monitor.service`：用户态工具报告缺少 `-Dlibtracefs=enabled` 构建支持。
- `ndctl-monitor.service`：报告 `no dimms to monitor`；当前 CXL/ND sysfs 设备目录为空。
- `systemd-networkd-wait-online.service`：等待网络超时；`eno8303` 已 routable/configured，另一个已连线端口 `eno12399np0` 仍 degraded/configuring。

内核错误级日志还有 BIOS 禁用/不支持 SGX、`i801_smbus` busy 信息。可用的上次启动日志中没有这些服务或内核错误的条目，不能据此断言为既有故障或本次升级回归。以上不影响已实测的 A.4 接口，但尚未修复；原始日志在 `post-reboot/commands.json`。本次工作没有修改这些服务或网络配置。

## A.5：新内核设为长期默认（已完成）

2026-12-09 15:06（Asia/Shanghai），按用户“在物理机验证新内核；通过后设为长期默认，保留旧内核供手动回退”的明确要求完成切换。

切换前重新执行 31 项物理机检查，全部通过；另在当前新 Host 上启动独立 Firecracker Guest，使用 1 vCPU / 1 GiB、无磁盘或网络接口。Guest 版本为 `6.19.9-idax-asb-guest`，DAMON 实测 `N/-1 → Y/54 → N/-1`，输出 PASS 后 halt，随后清理本次创建的 VMM。内核 taint 仍为 `0`。

当前状态：

| 项目 | 已核验的值 |
| --- | --- |
| 当前运行 / 长期默认内核 | `6.19.9-idax-asb-host` |
| 持久默认菜单 | `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9-idax-asb-host` |
| 手动回退菜单 | `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+` |
| 默认配置来源 | `/etc/default/grub.d/99-asb-known-good.cfg`，`GRUB_SAVEDEFAULT=false` |
| 一次性覆盖 | `next_entry=` 为空 |
| 旧内核保留 | `/boot/{vmlinuz,initrd.img,System.map,config}-6.19.9+` 和 `/lib/modules/6.19.9+` 均保留；RAID 模块版本正确 |

已执行 `update-grub` 和 `grub-script-check`，核实生成配置的默认项，以及新旧菜单各自引用的镜像/initramfs 路径。新旧两套共八个启动文件的 SHA256 在变更前后完全一致。配置变更前备份了 drop-in、`grub.cfg`、`grubenv`；本次未再次重启，当前正在运行的新内核继续运行，后续普通重启默认仍选新内核。

需要回退时，在物理或带外控制台的 GRUB 菜单中选择 **Advanced options for Ubuntu → Ubuntu, with Linux 6.19.9+**。手动选择旧内核不会自动改写长期默认。

全部证据位于 Host 输出目录的 `default-promotion-20261209T150441/`：`validation.json` / `commands.json` 为切换前物理机复验，`guest-smoke-result.json` / `guest-console.log` 为新 Host 上的 Guest 冒烟，`default-promotion-result.json` / `promotion-commands.json` 为默认切换及文件保留证据；目录内另有变更前备份和生成后的 `grub.cfg.after`。profile 分别链接历史 A.4、此次复验、Guest 冒烟与最终默认切换结果。
