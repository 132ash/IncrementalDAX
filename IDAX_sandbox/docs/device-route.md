# P0 设备路线

采用 **Platform-MMIO + 独立只读 GPA aperture**，两种存储模式均使用 virtio-MMIO，保留 `pci=off`。

核查对象为 AgentENV `29360d3d8bbecaef69ace0d0077cb59b94fb0f15` 工作树和
Firecracker fork `90288c397`（Cargo 版本 `1.15.1-patch-v1`）。远端分支当前已推进到
`5c4ce47a2`，本次不把该分支头冒充 v1 基线。正式 release 二进制也已取得；构建以明确的源码提交为准。

| PCI 必需能力 | 本地源码核查 |
| --- | --- |
| 自定义非 virtio PciDevice | 底层 trait 存在；`PciDevices` 的挂载与注册路径只管理 virtio，需要新增通道 |
| BAR0 128 KiB + 64-bit BAR2 | 底层分配器有 64-bit MMIO；当前管理器只注册 virtio capability BAR，需要自定义资源/总线实现 |
| 现有 guest MSI / INTx | `attach_pci_segment` 明确只使用 MSI-X，IRQ 表为全零；不能直接复用 guest 的 MSI/INTx 请求 |
| 自定义设备 snapshot/restore | `PciDevicesState` 仅枚举已知 virtio 设备，没有 IDAX 状态与恢复构造 |

四项不同时满足计划中的“顺畅可行”，因此不扩展 PCI 实现。

宿主 `/dev/kvm` 能创建 VM，但实测 `KVM_IDAX_SOURCE` 返回 `ENOTTY`。
现有 `6.19.9+` 宿主没有加载源码目录中的 IDAX KVM 扩展；源码有补丁不等于运行内核已有补丁。
来源邻页预映射验收需要使用仓库内带补丁的受控嵌套 KVM host，或者由运维切换到带补丁的宿主。
普通只读 KVM memslot 的 PFN 共享可独立验证，不能替代扩展验收。
