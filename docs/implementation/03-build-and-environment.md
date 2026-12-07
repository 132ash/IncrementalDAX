# 03. 环境准备与完整构建指南（Build & Environment）

> **一句话理解本章**：本章给出从零构建 **独立文件系统（`idaxfs/`）** 与 **AgentENV/Firecracker 沙箱版（`IDAX_sandbox/`）** 所需的硬件/工具链前提、标准构建与增量重编命令，以及向 Git 提交代码/实验摘要前必须通过的 **1 MiB 单文件与内容规范检查**。

---

## 1. 硬件、内核与软件栈前提

### 核心版本基线
| 组件 | 固定版本 / 提交 | 说明 |
| :--- | :--- | :--- |
| **Linux 内核（Guest & L1 Host）** | `6.19.9`（源码基线 `4a2b0ed2ac7a` + IDAX 补丁） | 两侧（OverlayBD 与 IDAX）统一使用同一 `6.19.9` 内核 |
| **Rust 工具链** | `1.94.0`（位于 `idaxfs/toolchains/rust`） | `IDAX_sandbox` 另需 `x86_64-unknown-linux-musl` target |
| **QEMU（`idaxfs`）** | `8.2.2` | 承载 `incremental-dax` PCI 设备与嵌套 L1 宿主启动 |
| **Firecracker（`IDAX_sandbox`）** | `1.15.1-patch-v1`（fork 提交 `90288c397d6d`） | musl release 静态构建，seccomp 保持开启 |
| **AgentENV** | 子模块固定提交（`idaxfs`: `6c67f92a` 补丁；`IDAX_sandbox`: `29360d3d` + `agentenv-native-input.patch`） | 不直接向远端推送子模块修改 |
| **Tools 盘（`IDAX_sandbox`）** | `0.1.0-idax.10`（定义于 `IDAX_sandbox/config/tools-version`） | 包含 `envd`、静态 `busybox` 与静态 musl `guest-helper`（含 VSOCK 缓冲批写与 `vmsplice` 探针） |

### 宿主机系统依赖
- `x86_64` Linux，具备 `root` 或免密 `sudo -n` 权限，开启嵌套 KVM、`ublk`、TUN、网络 namespace、`cgroup v2` 及 `pagemap` 读取能力。
- 常用系统编译依赖：`clang`、`gcc`、`make`、`musl-tools`、`libelf-dev`、`libssl-dev`、`flex`、`bison`、`cpio`、`e2fsprogs`、`busybox-static`、`qemu-system-x86`、`qemu-utils`、`docker`、`iptables`、`curl`、`jq`、`umoci`、`zstd`、`/usr/bin/python3`（需支持 `os.memfd_create`）。

> **为什么正式实验使用嵌套 L1 宿主机？**
> 当前物理机内核缺少 `KVM_IDAX_SOURCE` 扩展（实测返回 `ENOTTY`）。为避免替换物理机宿主内核，所有正式实验（`idaxfs` 与 `IDAX_sandbox`）均由脚本自动启动一台带补丁内核的专用 L1 嵌套 KVM 宿主机；**所有被测沙箱均运行在 L1 内部**（`IDAX_sandbox` 中全部被测沙箱均为 Firecracker）。

---

## 2. 独立文件系统 `idaxfs/` 完整构建

在仓库根目录先准备子模块与 AgentENV 补丁，随后进入 `idaxfs/` 完成全栈构建：

```bash
# 0. 初始化 AgentENV 子模块并应用 IDAX 存储补丁
git submodule update --init baselines/AgentENV
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py

# 1. 进入 idaxfs 并加载环境与固定 Rust 版本
cd idaxfs
source env.sh
rustup toolchain install 1.94.0 --profile minimal && rustup default 1.94.0

# 2. 准备 Linux 6.19.9 与 QEMU 8.2.2 源码并自动应用 5 个核心补丁
#    (linux-build, linux-filesystem, linux-memory, kvm-source-mapping, qemu-idax)
/usr/bin/python3 linux/idax/prepare.py

# 3. 编译 QEMU (含 incremental-dax PCI 设备)
bash linux/qemu/build.sh

# 4. 编译 Guest 内核与 L1 Host KVM 扩展内核
DAX_BUILD_JOBS=16 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh

# 5. 构建 Guest 根文件系统
bash linux/env/build-rootfs.sh

# 6. 编译 IDAX Rust 存储服务 (开启 ublk)
cargo build --release --features ublk --bins

# 7. 编译对比基线 AgentENV 持久化 ublk 守护进程
cargo build --release --locked \
  --manifest-path ../baselines/AgentENV/Cargo.toml \
  -p uvm-ublk-daemon \
  --target-dir build/agentenv-durable-target \
  -j 8
```

### 可选：构建 KASAN / KCSAN 调试内核与准备实验镜像
```bash
# 构建内核内存/并发检测器版本（供 demand_fanout_lab.py --profile kasan|kcsan 使用）
bash linux/env/build-kernel.sh kasan
bash linux/env/build-kernel.sh kcsan

# 准备与校验性能工作负载磁盘 (Prettier / Sphinx / Xarray)
/usr/bin/python3 performance/scripts/sparse_agent_prepare.py
/usr/bin/python3 performance/scripts/core_agent_prepare.py --verify-only

# 将当前构建冻结为独立实现快照（用于核心实验 --implementation 显式引用）
/usr/bin/python3 -c "import sys; from pathlib import Path; sys.path.insert(0, 'performance/scripts'); from experiment_support import freeze; freeze(Path('build/current-idax'))"
```

---

## 3. AgentENV / Firecracker 移植版 `IDAX_sandbox/` 构建

### 3.1 首次全量构建与本地 Registry / 工作负载准备
先满足上述 `idaxfs/` 基础产物前提（`idaxfs/build/kernel-basic/.config`、`kernel-native-host/.config`、`idaxfs/runtime/images/guest-root.ext4` 以及三个任务的 `base.ext4` fixture），再从**仓库根目录**执行：

```bash
# 1. 一键准备隔离 vendor、应用 src/ 与 patches/，并构建内核、Firecracker、tools.ext4、idax-native 与 AgentENV server
bash IDAX_sandbox/scripts/build.sh

# 2. 启动本地 Docker Registry 并导入基础容器资产
bash IDAX_sandbox/scripts/prepare-registry.sh

# 3. 准备实验工作负载镜像（P4 / M1.5 用 Xarray；论文评估 E1-E4 准备全部三仓库）
bash IDAX_sandbox/scripts/prepare-workload.sh
python3 IDAX_sandbox/scripts/paper_eval/prepare.py
```

关键构建产物位置（均在 `IDAX_sandbox/build/` 下，不入 Git）：
- Guest 内核：`build/kernel/vmlinux`
- L1 Host 内核：`build/kernel-host/arch/x86/boot/bzImage`
- Firecracker 二进制：`build/firecracker-target/x86_64-unknown-linux-musl/release/firecracker`
- Guest Tools 盘（含 `guest-helper`）：`build/tools.ext4`
- 存储后端与服务端：`build/cargo/release/idax-native`、`build/cargo/release/uvm-ublk-daemon`、`build/cargo/release/server`

### 3.2 二次开发时的增量重编速查
无需每次重跑整个 `build.sh`，按修改模块执行对应增量重编即可：

| 修改了哪些文件？ | 增量重编命令（从仓库根目录执行） |
| :--- | :--- |
| **`IDAX_sandbox/src/firecracker/*`** 或 `apply-firecracker.py` | `bash IDAX_sandbox/scripts/build-firecracker.sh` |
| **`IDAX_sandbox/src/agentenv/*`** 或 `apply-agentenv.py` | `source IDAX_sandbox/scripts/env.sh && python3 IDAX_sandbox/scripts/apply-agentenv.py && cargo build --release --locked --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server` |
| **`IDAX_sandbox/src/guest-helper/*`** | 先递增 `IDAX_sandbox/config/tools-version`（避免 AgentENV 命中旧 tools 缓存），再运行 `bash IDAX_sandbox/scripts/build-tools.sh` |
| **`IDAX_sandbox/src/storage/*`** | `source IDAX_sandbox/scripts/env.sh && python3 IDAX_sandbox/scripts/apply-storage.py && cargo build --release --locked --manifest-path IDAX_sandbox/Cargo.toml --target-dir IDAX_sandbox/build/cargo` |
| **`IDAX_sandbox/src/guest-platform.inc`**、`src/guest/*` 或 `config/guest.config` | `python3 IDAX_sandbox/scripts/apply-guest.py && bash IDAX_sandbox/scripts/build-kernel.sh` |
| **`IDAX_sandbox/scripts/{broker,control,configure}.py`** | 纯 Python 脚本，**无需重编**，重启 `server` 即可生效 |

### 3.3 在带补丁宿主机上直接启动 AgentENV 服务（手动调试）
```bash
# 生成配置文件（切换为原 OverlayBD 只需 --mode overlaybd）
python3 IDAX_sandbox/scripts/configure.py --mode idax

export API_ADDR=127.0.0.1:18080
export REGCTL_CONFIG="$PWD/IDAX_sandbox/runtime/regctl.json"
sudo -n -E IDAX_sandbox/build/cargo/release/server \
  --config "$PWD/IDAX_sandbox/runtime/idax.toml"
```

> **权限与同文件系统注意事项**：
> 1. **父目录可遍历权限**：AgentENV 会降权启动子进程，因此所有运行路径的父目录必须具备执行/遍历权限（例如宿主机 `/home/shao` 为 `0750` 时，物理机调试需通过 `/tmp/idax-m1-shao` bind mount 并设置 `IDAX_SANDBOX_RUN_ROOT`；L1 lab 挂载在 `/mnt/IDAX_sandbox` 下不受此影响）。
> 2. **同文件系统硬链接约束**：来源目录、工作目录与本地 snapshot repository 必须位于同一文件系统，否则跨盘硬链接会直接返回 `EXDEV` 失败（设计上严禁静默复制）。

---

## 4. 仓库结构与发布规范（Git 1 MiB 门禁）

为保证 Git 仓库轻量、可审查且不含构建产物、原始巨型日志或敏感凭证，提交前**务必执行两项自动化检查**：

```bash
# 1. 检查文档链接完整性、Python/Shell 语法与实验路由（从仓库根目录执行）
/usr/bin/python3 idaxfs/scripts/check_layout.py

# 2. 检查暂存区或全部 Git 历史：禁止大文件 (> 1 MiB) 与排除目录入库
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --index
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --all-history
```

### 核心准入与排除规则
- **单文件硬上限**：任意单个 Git blob 不得超过 **`1 MiB`**；
- **允许入库**：源码、补丁、轻量测试夹具、文档、图表（SVG/PNG）、汇总 CSV/JSON（如 `idaxfs/performance/data/{README.md,summary.csv,coverage.csv,contract.json,comparison.png,comparison.svg,mechanisms/README.md}` 以及 `IDAX_sandbox/results/paper-eval/` 下的汇总/图表/逐页精简 CSV）；
- **严禁入库**：`build/`、`target/`、`vendor/`、`runtime/`、`results/runs/`、`idaxfs/results/`、磁盘镜像（`.ext4`/`.qcow2`/`.raw`/`.img`）、原始日志（`.log`/`.pstats`）、归档包与本地凭据（`.env`、`.aws/`、`deepseekAPI`）。

---

> **上一篇**：[02. 核心接口与协议手册](02-interfaces-and-protocols.md) · **下一篇**：[04. 测试与验证体系](04-testing-and-verification.md)
