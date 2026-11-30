# 构建与运行环境

## 1. 依赖和目录

以下命令在 `incremental-dax/` 执行。当前实验基于 Linux 6.19.9、QEMU 8.2.2 和仓库内 Rust 工具链。需要 x86_64 Linux、KVM、ublk、C/C++ 编译器、make、Python 3、busybox、cpio、e2fsprogs，以及 rootfs 构建依赖。

| 路径 | 内容 |
| --- | --- |
| `linux/vendor/linux`、`linux/vendor/qemu` | 内核和 QEMU 源码 |
| `toolchains/rust/`、`env.sh` | Rust 工具链和项目环境 |
| `build/kernel-basic` | 正常性能内核 |
| `build/kernel-kasan`、`build/kernel-kcsan` | 内存/锁检查、竞争检查内核 |
| `build/kernel-native-host` | 带来源缺页支持、文件 THP 的测量宿主内核 |
| `build/qemu/`、`target/release/` | 项目 QEMU、native 后端 |
| `build/agentenv-durable-target/` | OverlayBD 对照后端 |
| `runtime/images/guest-root.ext4`、`runtime/runs/` | 启动根盘、每次实验的私有运行文件 |
| `performance/data/` | 最终与最近轮正交对比的配置和精简测量 |

Rust 的 OverlayBD 依赖来自 `../baselines/AgentENV/storage/`，native 封层和来源接口也在该工作区中。构建需要当前配套源码，版本信息随实验保存。

## 2. 编译

缺少 vendor 源码时先取得固定版本：

```bash
mkdir -p linux/vendor
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git linux/vendor/linux
git clone --depth 1 --branch v8.2.2 \
  https://gitlab.com/qemu-project/qemu.git linux/vendor/qemu
```

编译当前工作区：

```bash
source env.sh
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
DAX_BUILD_JOBS=16 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh
bash linux/env/build-rootfs.sh
cargo build --release --features ublk --bins
cargo build --release --locked --manifest-path ../baselines/AgentENV/Cargo.toml \
  -p uvm-ublk-daemon --target-dir build/agentenv-durable-target -j 8
```

`prepare.py` 按顺序应用补丁并复制驱动。basic 和检查内核启用 `VIRTIO_BALLOON`、`PAGE_REPORTING`；测量宿主另外启用 KVM、ublk、只读文件 THP、MEMCG 和 PSI。QEMU 构建还准备来源窗口观察所用的辅助库。

当前补丁包括来源范围与交接、清单/变化记录、回收后重装、活跃范围登记、来源窗口，以及 KASAN 影子地址修正。代码入口见[总体架构](ARCHITECTURE.md#7-源码导航)。

## 3. OverlayBD 对照

两侧正文块路径使用 Direct I/O，FLUSH/FUA 完成 data/index 持久化。对照运行器使用 `build/agentenv-durable-target/release/uvm-ublk-daemon`，每 VM 独立 ublk 设备和后端。

[native Direct I/O 补丁](../benchmarks/fixtures/agentenv/native-direct-io.patch)保存初始 upper、封存 lower、新 upper 的打开方式，以及 FLUSH 处理改动；[较早 FLUSH 补丁](../benchmarks/fixtures/agentenv/source.patch)保留历史对照来源。当前 AgentENV 工作区已包含配套改动，补丁用于核对或向匹配版本移植。

## 4. 实验运行方式

当前配对实验由 `demand_fanout_lab.py` 创建独立的 L1 宿主 VM，再在其中运行被测 L2。L1 使用 `kernel-native-host`，因此正常复现不需要替换物理宿主正在运行的 KVM 模块。物理宿主需要支持嵌套虚拟化，运行账户需要创建 ublk/cgroup、固定 CPU 和读取 pagemap 的权限。

每个 L2 为 4 vCPU/3 GiB。应用输入为 `build/memory-layout-files/fixture.ext4`，含 6 GiB 任务镜像、封存数据、训练信息及可选的预生成清单。fixture 构造与当前参数见[性能复现](../performance/TESTING.md)。

基本检查：

```bash
python3 -m unittest discover -s performance/scripts/tests -v
python3 -m unittest discover -s tests/unit -v
```

KASAN/lockdep 使用 `bash linux/env/build-kernel.sh kasan`；竞争诊断使用 `kcsan`。检查内核和正常性能内核分开运行。

## 5. 构建和版本记录

每批记录源码路径、构建号、配置、文件大小和修改时间；必要时直接比较字节。内容摘要在现有 native 构建中关闭。启动优化的 S0/S1 对照使用相同内核、QEMU 和后端，变化集中在清单准备与发布代码。

历史冻结目录包括 `build/memory-footprint-n0`、`build/startup-preparation-s0` 和 `build/startup-preparation-s1`。旧版本回归需要对应冻结产物；当前 `s1` 与 OverlayBD 对照使用当前工作区。每次输出选择新目录，日志和数据保留，运行盘在检查后释放。
