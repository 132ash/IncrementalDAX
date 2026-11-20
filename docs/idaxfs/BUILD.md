# 构建与运行

命令在 `incremental-dax/` 执行。已有实验主机为双路 Intel Xeon Platinum 8562Y+、128 个逻辑 CPU、503 GiB RAM，宿主 Linux `6.19.9+`。guest 使用 Linux `v6.19.9` 加项目补丁，QEMU 基于 `v8.2.2`，Rust 工具链为 1.94。

## 环境与目录

| 目录 | 内容 |
| --- | --- |
| `linux/vendor/linux`、`linux/vendor/qemu` | guest 内核与 QEMU 源码 |
| `toolchains/rust/` | Rust 工具链和 Cargo 缓存 |
| `build/kernel-{basic,kasan,kcsan}` | 普通、内存检查、竞争检查内核 |
| `build/qemu/` | 定制 QEMU |
| `runtime/images/guest-root.ext4` | guest 基础根盘 |
| `runtime/runs/` | 各次运行的私有磁盘和 socket |
| `results/validation/` | 语义测试的内容比较和日志 |

构建依赖 Linux x86_64、C/C++ 编译器、make、Python 3、Rust、KVM、busybox、cpio、e2fsprogs、QEMU 构建依赖及 debootstrap/chroot 工具。OverlayBD 对照使用宿主 ublk，实验进程需要创建设备的权限；物理页测量需要读取宿主 pagemap。

首次准备源码：

```bash
mkdir -p linux/vendor
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git linux/vendor/linux
git clone --depth 1 --branch v8.2.2 \
  https://gitlab.com/qemu-project/qemu.git linux/vendor/qemu
git clone --depth 1 --branch v2026.09.22 \
  https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git linux/vendor/xfstests
```

## 编译和启动

```bash
source env.sh
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
bash linux/env/build-kernel.sh basic
bash linux/env/build-rootfs.sh
cargo build --release --features ublk --bins
python3 linux/env/run-guest.py --profile basic --interactive
```

`prepare.py` 复制当前驱动并应用内核补丁。内核构建默认并发 8，可设置 `DAX_BUILD_JOBS`。构建脚本启用 `CONFIG_VIRTIO_CONSOLE=y`；guest 根盘包含 Python、e2fsprogs、fsx、fsstress 和 xfstests。项目只读挂载于 guest `/host`。

各次 VM 使用基础根盘的独立 qcow2 overlay，以及本次创建的数据盘与 scratch 盘。保存内容比较、配置、结果 JSON 和日志后清理运行盘。

当前池封存使用宿主 KVM 扩展，在 KVM 空闲时加载：

```bash
python3 linux/host-kvm/build.py --jobs 16
bash linux/host-kvm/modules.sh load
```

测试结束后执行 `bash linux/host-kvm/modules.sh restore`。涉及内核引用或并发改动时，分别以 `build-kernel.sh kasan` 或 `build-kernel.sh kcsan` 构建对应检查内核。

## OverlayBD 对照

对照路径为 `guest ext4 → virtio-blk → 宿主 ublk → AgentENV daemon → OverlayBD`。各 VM 使用独立设备和 daemon，复用相同 QEMU、guest 内核、数据与工作负载。

[AgentENV FLUSH 补丁](../benchmarks/fixtures/agentenv/source.patch)声明 `UBLK_ATTR_VOLATILE_CACHE`，将 FLUSH 送入原生 data/index 同步；处理 FLUSH 时跳过未定义的 `start_sector`。

首次建立独立构建目录：

```bash
git -C ../baselines/AgentENV worktree add --detach \
  "$PWD/build/agentenv-durable-source"
git -C build/agentenv-durable-source apply "$PWD/benchmarks/fixtures/agentenv/source.patch"
cargo build --release --locked --manifest-path build/agentenv-durable-source/Cargo.toml \
  -p uvm-ublk-daemon --target-dir build/agentenv-durable-target -j 8
```

性能运行指定该目录下的 `uvm-ublk-daemon`。同步检查通过 fsync、fdatasync、O_DSYNC 和重开后的逐字节读回确认 data/index 持久化。checkpoint 使用原生 restack，封存 upper 并创建新 upper。

实验命令及参数见 [performance/TESTING.md](../performance/TESTING.md)，当前配置见 [performance/CONFIGURATIONS.md](../performance/CONFIGURATIONS.md)。

## Native P3/P4 构建与运行

`linux/env/build-kernel.sh` 为 basic/KASAN 配置启用 `VIRTIO_BALLOON` 与 `PAGE_REPORTING`。重新构建 QEMU 以包含 `incremental-dax.external-sources=on` 和 native VMState。normal/native 默认保持迁移阻止；完整 VM 控制器显式开启外部来源恢复，并拒绝 writable/prepared binding。

原生 checkpoint 的控制请求是 `{"operation":"checkpoint"}`，响应含 durable snapshot 配置、sealed 数据路径、代号、正文复制字节数和 seal/index/publish 分段。调用方在请求前冻结 ext4、完成驻留缓存交接后 thaw。接口语义见 [NATIVE-CHECKPOINT](NATIVE-CHECKPOINT.md)，成套构建与实验命令见 [P3/P4 测试入口](../improvement/20261112-overlaybd-native/TESTING.md#p3p4-native-checkpoint-与部署入口)。

## Native 范围映射与文件大页

`0039-native-mapping.patch` 接入驻留 PTE 交接和范围失效，宿主 KVM `0002-idax-source-prefetch.patch` 提供只读来源 fault 的邻页准备，QEMU 通过 `0040-qemu-native-source.patch` 接入登记接口。`prepare.py` 按顺序应用这些补丁，复制当前驱动和设备模型。

文件大页实验启用 `CONFIG_READ_ONLY_THP_FOR_FS`。可构建独立宿主内核，在专用 L1 VM 中运行配对实验：

```bash
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh
python3 performance/scripts/native_mapping_lab.py --output results/native-mapping-run --stage e1 e2 e3 e4 --rounds 3 --modes n0 n1 --file-thp
```

`build-lab.sh` 基于 basic 配置加入 KVM、ublk、文件 THP 和 tracing histogram，产物为 `build/kernel-native-host/arch/x86/boot/bzImage`。N0 构建保存方法、对照矩阵、探针编译及完整命令见 [映射测试](../improvement/20261120-native-mapping/TESTING.md)。后端依赖 AgentENV 的只读 `sealed_live_view`；原位封层后关闭旧 upper 的可写引用，使 sealed inode 可以聚合为文件 THP。
