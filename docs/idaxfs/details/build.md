# 构建与运行环境

实验主机为双路 Intel Xeon Platinum 8562Y+，128 个逻辑 CPU、503 GiB RAM，宿主 Linux `6.19.9+`。guest 使用 Linux `v6.19.9` 加本项目补丁，QEMU 基于 `v8.2.2`。性能控制通道要求 guest 的 `CONFIG_VIRTIO_CONSOLE=y`（构建脚本显式启用）。guest 根盘包含 Python、e2fsprogs、fsx、fsstress 和 xfstests 工具。

## 目录与依赖

| 位置 | 内容 |
| --- | --- |
| `linux/vendor/linux`、`linux/vendor/qemu` | 对应版本的源代码 checkout |
| `toolchains/rust/` | 项目 Rust 1.94 工具链及 Cargo 缓存 |
| `build/kernel-{basic,kasan,kcsan}` | 普通、内存/锁检查、竞争检查内核 |
| `build/qemu/qemu-system-x86_64` | 定制 QEMU |
| `runtime/images/guest-root.ext4` | guest 基础根盘 |
| `runtime/runs/` | 每次测试的私有磁盘、socket 和运行记录 |

构建使用 Linux x86_64、C/C++ 编译器、make、Python 3、Rust、KVM、busybox、cpio、e2fsprogs、QEMU 构建依赖及 Ubuntu debootstrap/chroot 工具。AgentENV 对照需要宿主 ublk 支持和创建私有 ublk 设备的 sudo 权限；物理页计量需要读取宿主 pagemap 的权限。

首次在 `incremental-dax/` 的空 vendor 目录准备固定版本：

```bash
mkdir -p linux/vendor
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git linux/vendor/linux
git clone --depth 1 --branch v8.2.2 \
  https://gitlab.com/qemu-project/qemu.git linux/vendor/qemu
git clone --depth 1 --branch v2026.09.22 \
  https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git linux/vendor/xfstests
```

随后构建：

```bash
source env.sh
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
bash linux/env/build-kernel.sh basic
bash linux/env/build-kernel.sh kasan
bash linux/env/build-kernel.sh kcsan
bash linux/env/build-rootfs.sh
cargo build --release --features ublk --bins
```

`prepare.py` 将当前驱动复制到 guest 内核树，并应用维护中的补丁序列。内核默认并发 8，可设置 `DAX_BUILD_JOBS`。已生成的内核配置保存在对应 build 目录。

每次测试以基础根盘生成新的 qcow2 overlay，即只记录本次根盘修改的写时复制文件；数据盘和 scratch 盘由本次运行创建。根盘锁协调 VM 启动和根盘重建。通过全部快照验证后，实验工具保存控制记录并清理本次运行盘。当前测量入口和证据位置见[测试方案](../TESTING.md)与[结果](../RESULTS.md)。

交互 guest：

```bash
python3 linux/env/run-guest.py --profile basic --interactive
```

池封存使用宿主 KVM 扩展。在 KVM 空闲时执行：

```bash
python3 linux/host-kvm/build.py --jobs 16
bash linux/host-kvm/modules.sh load
```

完成 VM 测试后执行 `bash linux/host-kvm/modules.sh restore`。加载与恢复脚本检查 `/dev/kvm` 的活动使用者。

项目只读挂载于 guest `/host`。环境检查与文件系统回归入口见[测试方案](../TESTING.md)。
