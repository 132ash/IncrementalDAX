# Linux、QEMU 与 KVM 集成

`idax/` 保存 guest 驱动，`qemu/` 保存设备及保存恢复控制器，`host-kvm/` 保存 KVM 来源映射补丁和提示实现，`patches/` 保存按功能合并的 Linux 与 QEMU 补丁。

`/usr/bin/python3 linux/idax/prepare.py` 从固定上游内容准备当前实现，核对已有文件后应用补丁并复制驱动。KVM 扩展编入独立 L1 宿主，使用 `bash linux/host-kvm/build-lab.sh` 构建。

当前开关见 [lightweight-features.json](qemu/lightweight-features.json)，完整架构见[设计文档](../../docs/design/02-challenges-and-architecture.md)，编译与目录说明见[构建指南](../../docs/implementation/03-build-and-environment.md)。
