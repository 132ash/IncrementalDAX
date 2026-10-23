# 4. 已准备的环境

本页保留 2026-10-21 的环境准备记录；当前功能和验证结论见 [当前实现](../current/implementation.md)。DAX 文件系统的设计协议与验收要求见
[05：DAX 实现计划](../design/05-dax-implementation-plan.md)，不再与环境安装步骤混在一起。

工作目录固定为 **`/home/shao/IncrementalDAX_moti/incremental-dax`**。
修改和运行的是 **guest 内核**。本次没有更换宿主内核、修改 `/boot` 或 GRUB，
没有要求重启宿主，也没有在宿主加载实验模块。

## 4.1 进入环境

```bash
cd /home/shao/IncrementalDAX_moti/incremental-dax
source env.sh
```

`env.sh` 设置项目独立的 Rust 工具链、Cargo 缓存和 Linux 源码路径，并切换到上述
工作目录。无论从哪里 source，都会使用同一目录布局；不依赖 `/tmp` 下的旧工具链。

## 4.2 目录如何组织

| 目录/文件 | 内容 | 是否进入主仓库 |
| --- | --- | --- |
| `src/`、`steps/A1–A8/` | 已有 Rust 存储核心与分步测试记录 | 是 |
| `env.sh` | 统一工作目录和工具链入口 | 是 |
| `toolchains/README.md` | 工具链位置和使用说明 | 是 |
| `toolchains/rust/` | Rust 1.94、rustup、cargo、依赖缓存 | 否，实际保存在项目目录 |
| `linux/env/` | 内核/根盘构建、guest 启动及环境验证脚本 | 是 |
| `linux/vendor/linux/` | 独立 Linux 6.19.9 源码树，自己的 `incremental-dax` 分支 | 否，自带独立 Git；后续功能补丁需另行纳入主项目 |
| `linux/vendor/xfstests/` | 上游 xfstests 源码 | 否，自带独立 Git |
| `build/kernel-basic/` | 基础 guest 内核构建输出 | 否 |
| `build/kernel-kasan/` | KASAN + lockdep guest 内核输出 | 否 |
| `build/kernel-kcsan/` | 常规 KCSAN guest 内核输出 | 否 |
| `build/kernel-kcsan-strict/` | 严格 KCSAN guest 内核输出，用于扩展诊断 | 否 |
| `build/guest-root/` | Ubuntu guest 根文件系统构建目录 | 否，含 root 所有的文件 |
| `build/probes/` | 简单探测的临时 initramfs 和 fixture | 否，探测结束自动清理 |
| `runtime/images/guest-root.ext4` | 工具根盘，逻辑容量 4 GiB 的稀疏文件 | 否 |
| `runtime/runs/<时间-配置>/` | 每次 VM 的 root overlay、test/scratch/pmem 盘 | 否，退出后留存供排错 |
| `target/` | Cargo 构建缓存 | 否 |
| `results/environment/` | 环境验证摘要、配置和日志 | 摘要及验收串口记录纳入；大构建日志/完整生成配置忽略 |

详细命令说明见 [`linux/README.md`](../../../incremental-dax/linux/README.md)。
环境验证只放在 `results/environment/`；以后 A9–A13 的功能测试仍分别放入对应
`steps/A*/`，避免把原生 ext4 的环境测试当成新文件系统验收。

## 4.3 已准备的组件

| 组件 | 实际准备内容 | 用途 |
| --- | --- | --- |
| 宿主虚拟化 | 已有 KVM 可用，QEMU 8.2.2；当前用户可创建 VM | 运行独立 guest，不需要 AgentENV 服务 |
| 宿主补装工具 | debootstrap、attr、libaio-dev、liburing-dev 及其依赖 | 构建根盘和补齐文件系统测试依赖 |
| 持久 Rust 工具链 | 将原临时 cargo/rustup 完整复制进 `toolchains/rust/` | 编译现有 core 和真实 OverlayBD 输入适配 |
| 内核源码 | 自己的 Linux 6.19.9 checkout；未修改其他用户的源码树 | 后续 ext4、DAX、设备接口开发 |
| 基础 guest 内核 | `6.19.9-incremental-dax-basic` | 功能验证、正常构建下的计数/时延测试 |
| 内存/锁检查内核 | `6.19.9-incremental-dax-kasan`；KASAN、PROVE_LOCKING、DEBUG_VM、故障注入 | A11/A12 页生命周期、失效和锁问题检查 |
| 数据竞争内核 | `6.19.9-incremental-dax-kcsan`；常规 KCSAN、DEBUG_VM、故障注入 | A11–A13 并发访问检查 |
| Guest 用户空间 | Ubuntu 24.04 minbase + GCC、Python、BusyBox、iproute2、文件系统工具 | 可实际运行测试，也可进入串口 shell |
| 文件系统工具 | e2fsprogs、dmsetup、attr/acl、xfsprogs、fio、trace-cmd、strace | 格式化一次性测试盘、文件操作、DAX 路径和故障分析 |
| 测试套件 | guest 内编译 xfstests，含 fsx/fsstress；补齐 xfslibs-dev 等构建依赖 | 对照 ext4 回归和后续新 FS 验收 |
| DAX 设备 | QEMU virtio-pmem + 宿主共享普通文件，guest `/dev/pmem0` | 真实 guest fsdax 路径，不要求宿主有物理 pmem |
| 控制与输入 | 只读 9p 项目目录、QEMU 用户态 NAT、Python HTTP 服务 | 传入测试脚本、准备本地输入源 |

基础、KASAN、常规 KCSAN 和额外的严格 KCSAN 内核均内建启动所需的 ext4、virtio-blk/net/pmem、9p 和 DAX 驱动，
不借用宿主的 `.ko` 文件。完整配置保存在各自构建目录 `.config`，另复制到
`results/environment/kernel-*.config`。为了限制磁盘占用，没有开启大型 DWARF/BTF
调试信息；保留符号和内核诊断能力。需要 GDB 源码调试时可在单独配置中开启。

## 4.4 实际验证结果

本次检查的结果、失败修正和原始输出入口见
[`results/environment/README.md`](../../../incremental-dax/results/environment/README.md)。

环境验收检查的内容如下：

- 使用项目内持久工具链复跑 A1–A8 和 OverlayBD 适配测试。
- 三种项目内核分别启动 guest，而不只是生成 `.config`。
- 原生 ext4 的 STATX_ATTR_DAX、两页 read/MAP_SHARED 字节，以及关闭 fd 后继续映射。
- ftrace 确认实际进入 `dax_iomap_rw` 和 `dax_iomap_fault`。
- 独立普通 block 测试盘上的 fsx、fsstress、xfstests `generic/001`。
- guest 本地 HTTP 服务返回确定的输入字节；检查内核是否出现 BUG、WARNING 或
  KASAN/KCSAN/锁诊断。

基础、KASAN 和常规 KCSAN 的完整检查均已通过。
额外的严格 KCSAN 首次运行报告 `d_alloc_parallel / lockref_get_not_dead` 数据竞争，
该次运行明确失败并保留原始日志；单独构建严格配置后的复测通过，但未证明根因已解决。
没有修改原生内核来规避它，也没有过滤该诊断；
不能把常规配置的通过解释为严格模式问题已经修复。严格模式可用
`bash linux/env/build-kernel.sh kcsan-strict` 和
`python3 linux/env/run-guest.py --profile kcsan-strict` 独立构建、复现。

这些检查用于确认工具链、启动路径、测试工具和原生 DAX 环境可用。
**它们没有连接 Rust 视图到内核，也没有实现新文件系统的 COW、mmap 切换或 checkpoint；
A9–A13 仍是待开发步骤。** 普通 ext4 不支持的 reflink/dedupe 等 fsx 功能会由工具禁用，
不会被记录为新功能已通过。

## 4.5 日常使用

### 快速验证 DAX 基础路径

```bash
source env.sh
python3 linux/env/probe.py --log results/environment/probe-basic.log
```

默认使用项目编译的基础 guest 内核，不再默认使用 `/boot` 中的宿主内核。
脚本创建小型 initramfs 和临时 pmem 文件，测试后自动清理。

### 运行完整环境测试

```bash
python3 linux/env/run-guest.py --profile basic
python3 linux/env/run-guest.py --profile kasan
python3 linux/env/run-guest.py --profile kcsan
```

默认 4 vCPU、4 GiB RAM，每次创建独立根盘 overlay 和两张 512 MiB 稀疏测试盘，
另有 128 MiB 的 pmem fixture。日志写到 `results/environment/guest-<配置>.log`。
启动器使用 600 秒超时，测试失败会返回非零状态，不会把 guest 正常关机误判为成功。

### 进入交互 guest

```bash
python3 linux/env/run-guest.py --profile basic --interactive
```

| guest 路径/设备 | 作用 |
| --- | --- |
| `/`、`/dev/vda` | 工具根盘的本次运行 overlay |
| `/host` | 项目只读共享；不能通过它改写宿主源码 |
| `/dev/vdb` | 本次运行的新 test 盘 |
| `/dev/vdc` | 本次运行的新 scratch 盘 |
| `/dev/pmem0` | 本次运行的 DAX fixture |
| `/opt/xfstests` | 已编译的测试套件 |
| `/trace` | tracefs |
| `/sys/kernel/debug` | debugfs 和适用的故障注入入口 |

交互模式不自动格式化 test/scratch，不自动运行环境测试。退出 shell 会关闭 VM。
默认没有 SSH，也没有宿主端口转发；串口 shell 足够用于当前开发。

### 修改代码后重新构建

```bash
DAX_BUILD_JOBS=8 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=8 bash linux/env/build-kernel.sh kasan
DAX_BUILD_JOBS=8 bash linux/env/build-kernel.sh kcsan

# 只有更新 guest 工具、init 或 xfstests 时才需要重建根盘。
bash linux/env/build-rootfs.sh
```

内核脚本首次生成配置，后续增量构建不会覆盖手工配置。可以使用：

```bash
make -C "$DAX_KERNEL" O="$DAX_WORK/build/kernel-basic" menuconfig
```

修改新内核配置后应重新跑对应 guest 验证。基础根盘被所有运行 overlay 引用，
不要在 VM 存活期间重建它；先退出相关 VM，再重建并创建新的运行目录。

## 4.6 重建环境与资源管理

源码、编译输出、镜像和工具链已经实际存放在项目下，但大型生成文件不提交 Git。
因此换一台机器仅 checkout 主仓库并不足以获得完整环境；需准备 Ubuntu 构建工具、
获取 Linux/xfstests 源码、安装项目 Rust 工具链，再运行上述构建脚本。
当前源码来源是 Linux stable `v6.19.9` 和 xfstests `v2026.09.22`；各自 Git 树保留来源。
这不是额外的内容摘要校验流程，没有添加哈希/SHA256 验收。

在新的 Ubuntu 24.04 宿主上，先准备工具；当前机器已经具备：

```bash
sudo apt-get update
sudo apt-get install -y build-essential git rsync flex bison bc libssl-dev \
  libelf-dev libncurses-dev pkg-config cpio busybox-static qemu-system-x86 \
  qemu-utils debootstrap e2fsprogs attr libaio-dev liburing-dev
```

需要当前用户可访问 `/dev/kvm`，以及构建根盘所需的 sudo 权限。仅编译和运行 guest
不需要宿主 DAX/pmem 内核配置。Rust 使用项目内 1.94 工具链，位置和迁移说明见
[`toolchains/README.md`](../../../incremental-dax/toolchains/README.md)。

目录约定：

```bash
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git linux/vendor/linux
git -C linux/vendor/linux switch -c incremental-dax
git clone --depth 1 https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git linux/vendor/xfstests
```

这些命令仅用于空目录重建，当前机器不需要重新执行。
`build-rootfs.sh` 在需要时运行 debootstrap，再用隔离 mount namespace 的 chroot 安装包；
通过 policy-rc.d 禁止在构建 chroot 启动服务。内核脚本只构建 guest bzImage，不执行宿主
`make install` 或 `modules_install`。

`runtime/runs/` 保留测试失败现场，会随运行增长。确认 VM 已退出且不需排错后，可以
删除对应运行目录；不要删除仍被 overlay 引用的基础根盘。完整构建日志及已安装包缓存
不应混进源码目录。测试时的磁盘/内存占用与剩余空间见环境结果摘要。

后续仍需开发的设备 slot 协议、跨挂载共享、混合页路径和内核故障点都列在
[DAX 实现计划](../design/05-dax-implementation-plan.md)。它们不是尚未安装的环境依赖。
