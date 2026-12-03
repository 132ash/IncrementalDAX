# 构建与运行

命令在 `idaxfs/` 下执行。源码基于 Linux 6.19.9、QEMU 8.2.2，Rust 使用仓库内工具链。运行需要 x86_64、嵌套 KVM、ublk、cgroup v2，以及创建块设备、固定 CPU 和读取 pagemap 的权限。

## 当前目录

| 路径 | 内容 |
| --- | --- |
| `linux/vendor/linux`、`linux/vendor/qemu` | 固定上游源码和准备后的工作树 |
| `linux/idax`、`linux/qemu`、`linux/host-kvm` | guest 驱动、设备与控制器、KVM 来源映射 |
| `linux/qemu/lightweight-features.json` | 当前共享块索引、窗口、read 与恢复提示开关 |
| `build/kernel-basic`、`build/kernel-kasan` | 正常及 KASAN/lockdep 内核 |
| `build/kernel-native-host`、`build/qemu` | L1 宿主内核和 QEMU |
| `target/release`、`build/agentenv-durable-target` | IDAX 和 OverlayBD 后端 |
| `build/agent-performance/reference` | 最新实验的固定生产实现来源 |
| `build/agent-performance/idax` | 同一生产实现加测量 hook 的运行副本 |
| `build/agent-performance/offline`、`cache-layout` | 离线实验输入与内核页结构偏移记录 |
| `build/sparse-agent-lab-fixtures.ext4` | 包含三项任务 packed 正文的实验磁盘 |
| `build/sparse-agent-fixtures/*/base.ext4` | 实验磁盘引用的外部 raw ext4 输入 |
| `runtime/images/guest-root.ext4` | 沙箱启动根盘 |

## 编译

先在仓库根目录准备[AgentENV 存储依赖](../../idaxfs/dependencies/README.md)：

```bash
git submodule update --init baselines/AgentENV
python3 idaxfs/dependencies/prepare_agentenv.py
cd idaxfs
```

依赖包括 C/C++ 编译器、make、ninja、Python 3、busybox、cpio、e2fsprogs，以及 QEMU 和 rootfs 构建依赖。运行脚本使用系统 `/usr/bin/python3`，需要 Linux `os.memfd_create`。

Rust 工具链不随 Git 发布。机器上安装 `rustup` 后，首次在本目录准备已验证的版本：

```bash
source env.sh
rustup toolchain install 1.94.0 --profile minimal
rustup default 1.94.0
```

`env.sh` 将 Rust 与 Cargo 的数据目录设在本项目的 `toolchains/rust/`，该目录由 Git 忽略。

缺少 vendor 源码时取得固定版本：

```bash
mkdir -p linux/vendor
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git linux/vendor/linux
git clone --depth 1 --branch v8.2.2 \
  https://gitlab.com/qemu-project/qemu.git linux/vendor/qemu
```

构建当前工作区：

```bash
source env.sh
/usr/bin/python3 linux/idax/prepare.py
bash linux/qemu/build.sh
DAX_BUILD_JOBS=16 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh
bash linux/env/build-rootfs.sh
cargo build --release --features ublk --bins
cargo build --release --locked --manifest-path ../baselines/AgentENV/Cargo.toml \
  -p uvm-ublk-daemon --target-dir build/agentenv-durable-target -j 8
```

IDAX 的 OverlayBD 依赖来自 `../baselines/AgentENV/storage/`，当前工作区包含配套原位封层和共享索引实现。对照后端同样使用 durable FLUSH/FUA 和正文 Direct I/O。

`prepare.py` 从固定上游内容应用五个功能补丁，再复制驱动和设备源文件：

| 补丁 | 内容 |
| --- | --- |
| [linux-build.patch](../../idaxfs/linux/patches/linux-build.patch) | 驱动接入与构建配置 |
| [linux-filesystem.patch](../../idaxfs/linux/patches/linux-filesystem.patch) | ext4、DAX、文件缓存接口与布局变化 |
| [linux-memory.patch](../../idaxfs/linux/patches/linux-memory.patch) | folio、映射、页报告和并发状态 |
| [kvm-source-mapping.patch](../../idaxfs/linux/host-kvm/kvm-source-mapping.patch) | 来源缺页、提示和恢复 |
| [qemu-idax.patch](../../idaxfs/linux/patches/qemu-idax.patch) | 设备构建、QAPI、KVM 来源与窗口接口 |

准备过程接受上游或当前已准备内容，通过直接字节比较识别状态，可重复执行。此次补丁合并后，49 个上游文件与合并前逐字节一致；最新构建保存的 16 个接口文件也一致。核对记录（本地 `../results/maintenance/20261203-consolidation/patch-consolidation.json`）。

## 实验输入与固定实现

当前性能复现使用已保留的实验磁盘和 raw ext4 输入。展开的容器 root、重复 packed 数据和历史构建已清理。独立运行需要宿主 packed 目录时，可从保留的 raw ext4 重建：

```bash
/usr/bin/python3 performance/scripts/sparse_agent_prepare.py \
  --inputs performance/fixtures/rl-rollout \
  --output build/sparse-agent-fixtures
```

从全新任务输入开始准备时，`sparse_agent_images.py` 获取清单中的固定镜像，`sparse_agent_prepare.py` 生成 ext4 和 packed 层；Prettier 输入通过 Docker 导出。实验镜像与命令清单共同标识输入。

保留的测量副本可直接核对：

```bash
/usr/bin/python3 performance/scripts/core_agent_prepare.py --verify-only
```

在全新构建完成且尚无 reference 的工作区，使用 `core_agent_prepare.py --freeze-current` 创建固定来源及测量副本；已有 reference 时，普通调用仅准备测量 hook 并核对生产文件。配置、文件元数据和内容采用直接字节比较。正式测量命令见[实验指南](../../idaxfs/performance/TESTING.md)。

## 运行宿主与检查内核

`demand_fanout_lab.py` 创建独立 L1，加载 `kernel-native-host`，再在其中运行 L2 沙箱。当前实验每个 L2 为 2 vCPU / 3 GiB，L1 为 24 vCPU / 24 GiB。KVM 修改由 L1 内核提供。

KASAN/lockdep 内核使用 `bash linux/env/build-kernel.sh kasan`；竞争诊断可重建 `kcsan`。检查内核与正式性能内核分开运行。功能入口见[验证](TESTING.md)。
