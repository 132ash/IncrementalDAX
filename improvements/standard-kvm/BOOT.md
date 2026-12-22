# 2 · 将宿主持久默认内核切换为 6.19.9+

2026-12-21 · 计划，待执行 · [第一步，定制内核基线](PLAN.md) · [第三步，重启后验证与优化](OPTIMIZATION.md)

**第一步基线验收后执行。** 将本机已有的 `6.19.9+` 设为 GRUB 持久默认。下一次和此后每次正常启动都选它。`6.19.9-idax-asb-host`（K）保留为手动回退项。配置核验完成后，**通知用户自行重启，然后停止**。不自动重启、定时重启、远程断电或自动续跑。

## 先认准两个内核

| 用途 | 本机正常菜单项，均位于 `Advanced options for Ubuntu` 下 | 判断依据 |
| --- | --- | --- |
| K，切换前默认，切换后手动回退 | `Ubuntu, with Linux 6.19.9-idax-asb-host` | 第一阶段运行版本，保留镜像、initramfs、模块和菜单 |
| B 和 O，切换后持久默认 | `Ubuntu, with Linux 6.19.9+` | [12 月 9 日更换记录](../../evaluation/AgentSandboxBench/docs/adapt/KERNEL_UPGRADE_RUNBOOK.md)保留的原宿主，旧探测对私有请求返回 ENOTTY |

当前 `/boot/vmlinuz.old` 和 `initrd.img.old` 指向 `6.8.0-155-generic`，不可据此选目标。避免数字索引、recovery 项和手改菜单文件。原机内核的 build 链接名含 `linux-6.19.9-ioctl`。保留其实际来源与已知差异，不能凭版本后缀或探测结果声称它与上游源码逐字相同。这里要验证 IDAX 无需宿主补丁，并在该机已有内核上运行。若发现它带有影响本路径的改动，先查清依赖，独立报告，不能把有依赖的结果算作通过。

## 写入前核对

1. 核对第一步的基线、复算结果、输入锁和三份计划摘要。将仓外私有批次的定位办法、当前 boot ID 摘要和第三步入口记在本阶段 `results/BOOT.md` 的交接记录中，完整环境及原始日志留在仓外。确认制品、镜像、工作树与数据卷可在重启后找回。
2. 核对机器、UEFI、实际引导盘、启动菜单、根盘与数据盘，确认用户可用控制台手动选回 K。检查其他用户或服务的活动作业、重启抑制、挂载和设备占用。先释放本批资源。存在会被重启中断的他人任务或无法回退时，报告具体阻塞，保留原状态。
3. 以下为只读检查示例。在 Bash 中逐项检查返回值。两个版本均要有可读的启动镜像、配套 initramfs、配置与模块目录。用仓外只读副本记录当前环境块、生成菜单、默认配置及摘要，比对本机 `IDAX_sandbox/build/kernel-baremetal-host/default-promotion-20261209T150441/default-promotion-result.json` 的两组指纹。若构建记录已清理，改用可核实的已知启动记录确认身份，不能只认文件名。

~~~bash
uname -r
cat /proc/sys/kernel/random/boot_id
findmnt -T /boot/grub/grubenv
sudo -n efibootmgr
sudo -n grub-script-check /boot/grub/grub.cfg
sudo -n grub-editenv /boot/grub/grubenv list
grep -HE '^(GRUB_DEFAULT|GRUB_SAVEDEFAULT)=' /etc/default/grub /etc/default/grub.d/*.cfg
sudo -n grep -E 'submenu |menuentry |next_entry|prev_entry|set default=|linux[[:space:]]|initrd[[:space:]]' /boot/grub/grub.cfg
for rel in 6.19.9-idax-asb-host 6.19.9+; do
    sudo -n sha256sum /boot/{vmlinuz,initrd.img,config,System.map}-"$rel"
    test -d "/lib/modules/$rel"
done
for driver in kvm kvm_intel ublk_drv; do
    modinfo -k 6.19.9+ -F vermagic "$driver"
done
~~~

4. 核对每项菜单内的 linux、initrd 和根文件系统参数一一匹配，旧内核启动盘控制器、根文件系统所需驱动内建或在对应 initramfs 中，实际数据盘与网卡驱动可用。按本机盘和网卡查 `megaraid_sas`、NVMe、`tg3`、`ice` 等。旧内核 KVM、Intel KVM、ublk 为模块，核验模块匹配和正常加载条件。无须重编、安装、删除或替换任何内核。
5. 确认 UEFI 使用本机 Ubuntu GRUB，`/etc/default/grub.d/99-asb-known-good.cfg` 覆盖主配置中的数字索引，生成菜单的普通默认分支与该文件一致。出现 EFI `BootNext`、非空 `next_entry`、`prev_entry`、`prev_saved_entry`、未处理的启动失败或其他待启动任务时，保留现场，先查明归属。若已经是本批设置的持久目标，直接核验并交接，不重复写入。

## 设置持久默认并验证

**仅在实际执行第二步、上面各项通过后运行。** 按本机[长期默认与回滚流程](../../evaluation/AgentSandboxBench/docs/adapt/KERNEL_UPGRADE_RUNBOOK.md)反向切换。使用完整菜单路径设置 [GRUB_DEFAULT](https://www.gnu.org/software/grub/manual/grub/grub.pdf#page=31)，保持 `GRUB_SAVEDEFAULT=false`。不设置单次启动项，不改动 EFI 启动顺序。若菜单标题、配置内容或环境块有意外变化，停止并重新核查。

~~~bash
sudo -n bash <<'GRUB'
set -euo pipefail
drop=/etc/default/grub.d/99-asb-known-good.cfg
menu=/boot/grub/grub.cfg
envfile=/boot/grub/grubenv
fallback='Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9-idax-asb-host'
target='Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+'
test "$(uname -r)" = 6.19.9-idax-asb-host
test "$(cat "$drop")" = "$(printf 'GRUB_DEFAULT="%s"\nGRUB_SAVEDEFAULT=false\n' "$fallback")"
grep -Fq "set default=\"$fallback\"" "$menu"
state=$(grub-editenv "$envfile" list)
if grep -Eq '^(next_entry|prev_entry|prev_saved_entry|initrdfail|recordfail)=.+' <<<"$state"; then
    exit 1
fi

backup=$(mktemp -d /var/backups/idax-grub.XXXXXXXX)
printf '备份目录 %s\n' "$backup"
cp -a "$drop" "$menu" "$envfile" "$backup/"
sha256sum /proc/sys/kernel/random/boot_id /boot/{vmlinuz,initrd.img,config,System.map}-{6.19.9+,6.19.9-idax-asb-host} > "$backup/unchanged.sha256"
cat > "$backup/target.cfg" <<'DEFAULTS'
GRUB_DEFAULT="Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+"
GRUB_SAVEDEFAULT=false
DEFAULTS
sh -n "$backup/target.cfg"
grep -Fxq "GRUB_DEFAULT=\"$target\"" "$backup/target.cfg"
for file in "$drop" "$menu" "$envfile"; do
    cmp "$file" "$backup/${file##*/}"
done

install -o root -g root -m 0644 "$backup/target.cfg" "$drop"
update-grub
grub-script-check "$menu"
cmp "$drop" "$backup/target.cfg"
test "$(grep -Fc "set default=\"$target\"" "$menu")" = 1
grep -F "submenu 'Advanced options for Ubuntu'" "$menu"
for rel in 6.19.9+ 6.19.9-idax-asb-host; do
    grep -F "menuentry 'Ubuntu, with Linux $rel'" "$menu"
    test -d "/lib/modules/$rel"
done
cmp "$envfile" "$backup/grubenv"
grub-editenv "$envfile" list
sha256sum -c "$backup/unchanged.sha256"
diff -u "$backup/grub.cfg" "$menu" || test "$?" = 1
GRUB
~~~

保存返回码和备份位置。逐项核对生成菜单的差异。普通分支必须唯一指向 `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+`。两项正常菜单的内核、initramfs 和根盘参数必须与写入前一致，环境块未改，boot ID 未变，`uname -r` 仍是 K。若有额外差异，先查清再交接。

### 失败与回退

- 写入、生成或核验失败时停止交接，不能通知用户重启。上面的命令遇错会退出。若已写入，先确认未重启且没有并发改动，再从本批备份用 `cp -a` 将 `99-asb-known-good.cfg` 和 `grub.cfg` 分别恢复至原路径。逐一比对备份，重新运行 `grub-script-check` 并核实默认回到 K。环境块只作对照，不能覆盖他人的预约。归属不清时保留现场并报告。
- 若重启后无法使用 `6.19.9+`，在控制台手选 K。手选只影响当次启动，之后默认仍为 `6.19.9+`。若需恢复 K 为持久默认，按上节流程对调目标和回退项，重新备份、生成并核验当时的菜单。

## 停在用户重启前

在交接记录中写入旧、新默认项、当前运行版本、手动回退项、备份位置、检查结论和复算入口。核对通过后，在当前会话明确通知用户。发送时填入实际名称和交接路径。

> 基线已保存并复算。GRUB 持久默认已核实为 6.19.9+，当前仍运行 6.19.9-idax-asb-host。请在方便时手动重启宿主机。若启动异常，可在 GRUB 的 Advanced options for Ubuntu 中手动选择 6.19.9-idax-asb-host。

通知后结束本步。**第三步交接按持久启动核验。** 将以下条件写入 `results/BOOT.md`，供重启后执行[第三步](OPTIMIZATION.md)时使用。它们取代原先的单次启动检查，其余功能与性能门槛不变。

- boot ID 已变，`uname -r` 返回 `6.19.9+`。
- 配置文件和生成菜单的持久默认均为 `6.19.9+`，无待生效的单次覆盖，K 仍可手动选择。
