# Linux 与 QEMU 支持

`idax/` 保存当前 guest 驱动；`patches/` 保存 Linux/ext4/DAX 和 QEMU 补丁；`qemu/` 保存设备模型、绑定管理和宿主 checkpoint 控制器；`env/` 保存构建与 guest 环境脚本。

[构建与启动](../docs/BUILD.md) · [读写与同步](../docs/ARCHITECTURE.md) · [checkpoint](../docs/ARCHITECTURE.md#checkpoint-与恢复) · [测试](../docs/TESTING.md)
