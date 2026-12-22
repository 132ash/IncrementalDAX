# 物理机持久启动交接

2026-12-21 · [第二步原文](../BOOT.md) · [第一步验收](ACCEPTANCE.md) · [基线](BASELINE.md) · [重启后入口](../OPTIMIZATION.md#确认本次启动和-b)

**第二步通过，等待用户手动重启。** 2026-12-21 23:14 CST 已切换 GRUB 持久默认。当前仍运行 `6.19.9-idax-asb-host`。本次未发起或预约重启。

| 项目 | 核验结果 |
| --- | --- |
| 原持久默认，现为手动回退项 | `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9-idax-asb-host` |
| 新持久默认，下一次及以后正常启动 | `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+` |
| 原配置、生成菜单、环境块及不变项摘要的备份 | `/var/backups/idax-grub.bRniFMtl`，root 0700 |
| 持久配置 | `/etc/default/grub.d/99-asb-known-good.cfg`，保留 `GRUB_SAVEDEFAULT=false` |
| 命令与复核 | 计划中的写入脚本返回 0。执行记录和独立复核在仓外 `boot/change.log`、`boot/change.rc`、`boot/verify-after.log` 和 `boot/after.sha256` |

`update-grub` 提示未启用 os-prober，实际菜单完整保留原有启动项。`grub-script-check` 通过。将旧菜单普通分支的默认值替换一次后，与生成菜单逐字节相同。两项正常菜单的镜像、initramfs 和根卷参数均未变化。grubenv 与备份一致，next_entry 为空，EFI 顺序未变，无 BootNext。当前内核、启动 ID 与两组共 8 个启动文件的摘要未变。

**启动异常时**在物理或带外控制台的 `Advanced options for Ubuntu` 中手选 `Ubuntu, with Linux 6.19.9-idax-asb-host`。用户已确认可手动回退。手选只对当次有效，之后普通启动仍选 `6.19.9+`。若需恢复 K 的长期默认，按[回退流程](../BOOT.md#失败与回退)重新备份并反向设置，不覆盖环境块。

## 如何定位基线

仓外目录为本机 `/data/idax-standard-kvm-IHCqR5Uo`，root 持有，权限 0700。宿主、工作树和数据卷与第一步一致，工作树位于根卷。仓库 HEAD 为 `522a9b647c0f2e6b5203715bc508f612f28fbbff`，实测时存在未提交文件，按内容摘要核对。原始启动标识、菜单和日志只保存在仓外。

| 对象 | SHA-256 |
| --- | --- |
| 当前 K 的 /proc/sys/kernel/random/boot_id，包含换行 | `3cd95c15c3724480b21734ea8b276335ab9ed698c22eb7de1ae6ae7f6c6df245` |
| lock-zero.json | `7615eb474903dc07884159c82c7b11b8a151a58a35a3c0b675beec6a77a9f761` |
| meta/receipts.sha256，824 个回执与输入文件 | `81b26d8adb26d57e109e43cacc45c78a846fc5b2a6db3c712ad46f434e8dea9d` |
| 仓内 [SHA256SUMS](SHA256SUMS)，178 项 | `15a538dd11119161b042f18e39a0ef908c2e02605ea4a8368b5544d960cb932f` |

按[复算命令](MEASUREMENTS.md#复算命令)核对三份原计划、镜像与回执，重新生成 8 张表再逐文件比较。已在运行层清理后验证一致。原始 165 项锁定文件在 `locked-inputs/`，其余 13 项及摘要清单在 `delivery/`，均按仓库相对路径保留。安装清单、制品和三个 OCI 镜像分别在 `lock/` 和 `oci/`。

## 写入前检查

- 逐项匹配 12 月 9 日的 default-promotion-result.json。当前启动 ID 与当时一致，两版镜像、initramfs、配置、System.map 共 8 个指纹一致。两版模块目录可读。原机 `6.19.9+` 的 build 链接名为 `linux-6.19.9-ioctl`。原有[能力记录](../../unpatched-host/results/REVIEW.md)显示私有请求返回 ENOTTY，本次在其 System.map 和 KVM 模块符号中未见 IDAX。没有据此认定来源为纯上游。
- UEFI 当前与首选均为 Ubuntu 0001，经 sdb1 的 shim 与 GRUB 跳转。EFI stub 的文件系统标识匹配 sdb2 的 /boot。两项均在 Advanced options for Ubuntu 内，使用对应版本的 vmlinuz 和 initrd.img、相同根卷和其余参数。主配置数字索引被唯一 drop-in 覆盖。普通菜单超时 5 秒。无 EFI BootNext，grubenv 仅有空 next_entry，无失败或待处理回退。只读副本及摘要在私有批次 `boot/before/` 和 `boot/*.sha256`。
- sdb3 承载根卷 LVM，sda1 为 /data，均由 MegaRAID 管理。fstab 与实挂一致。SCSI、sd、device mapper 和 ext4 内建。两版 initramfs 都有 megaraid_sas、LVM、AHCI、NVMe、tg3、ice 和 ice 固件，模块依赖和 vermagic 匹配。实际网络 tg3、ice 各有一口 UP。两条无关 PCI 桥的设备标签读取告警未影响驱动和设备路径核对。
- K 以内建方式提供 KVM 与 ublk。目标内核的 kvm、kvm_intel、ublk_drv 为配套模块，已核对依赖、加载选项、模块签名配置、Secure Boot 状态和预填配置，未在 K 上加载异版模块。实际加载和 EPT 须重启后验证。
- 本批无活动资源。复查没有其他计算任务或运行中的 CRI 工作负载。其他用户有空闲 SSH 与编辑器服务，重启会断开连接。现有 Docker 仅运行本地 registry。无阻止关机的锁或预约，只有系统延迟型抑制。dbus、libc6 的重启提示未安排重启。保留既有 ndctl-monitor、cxl-monitor、systemd-networkd-wait-online 失败和 kubelet 缺配置反复重试，未改动这些服务。

## 重启后交接

以下两项按[第二步持久启动要求](../BOOT.md#停在用户重启前)核对，取代第三步原文的一次性启动检查。

1. 比较 `sha256sum /proc/sys/kernel/random/boot_id`，必须与上表不同。运行 `uname -r` 必须得到 `6.19.9+`。
2. `/etc/default/grub.d/99-asb-known-good.cfg` 和 `/boot/grub/grub.cfg` 的普通默认均为 `Advanced options for Ubuntu>Ubuntu, with Linux 6.19.9+`。确认没有待生效的单次覆盖，K 的正常菜单仍可手选。任何一项不符，保留现场并报告，不重复预约或重启。

之后按[第三步](../OPTIMIZATION.md#确认本次启动和-b)新建独立批次，核对盘、网络、服务、时钟和模块。现有 `idax-m1-registry` 的数据在持久根卷，重启策略为 no。确认容器身份和绑定卷未变后，若仍停止则用 `sudo -n docker start idax-m1-registry` 恢复，再核对摘要。单独执行 stock 探测，再用同一独立构建 `--host-source off` 验证 B。K0 不能代替 B。用户要求两图一律 `--wait zero --cap 30.5`，只等保存、恢复和必要核验完成。其余功能和性能门槛保持原样。未安排自动续跑。
