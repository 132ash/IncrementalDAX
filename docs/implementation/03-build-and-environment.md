# 03. 环境准备与完整构建指南（Build & Environment）

> **一句话理解本章**：本章给出从零构建 **独立文件系统（`idaxfs/`）** 与 **AgentENV/Firecracker 沙箱版（`IDAX_sandbox/`）** 所需的硬件/工具链前提、标准构建与增量重编命令，以及向 Git 提交代码/实验摘要前必须通过的 **1 MiB 单文件与内容规范检查**。

---

## 1. 硬件、内核与软件栈前提

### 核心版本基线
| 组件 | 固定版本 / 提交 | 说明 |
| :--- | :--- | :--- |
| **Linux 内核（Guest & L1 Host）** | `6.19.9`（源码基线 `4a2b0ed2ac7a` + IDAX 补丁） | A 使用上游 `6.1.175` guest，C 使用集成内核。公平实验按[评测构建](../../evaluation/setup/README.md)选择安装 |
| **Rust 工具链** | `1.94.0`，通过 rustup 选择 | 集成构建另需 `x86_64-unknown-linux-musl` target。工具链和 Cargo 缓存由本机提供 |
| **QEMU（`idaxfs`）** | `8.2.2` | 承载 `incremental-dax` PCI 设备与嵌套 L1 宿主启动 |
| **Firecracker（`IDAX_sandbox`）** | `1.15.1-patch-v1`（fork 提交 `90288c397d6d`） | musl release 静态构建，seccomp 保持开启 |
| **AgentENV** | `0d9027e3c4e3acb1539ff12601372b622512bf55` | [源码和发行物锁](../../IDAX_sandbox/config/sources.lock.json) |
| **Tools 盘（`IDAX_sandbox`）** | 常规 A 用上游 `0.1.0`，C 用 `0.1.0-idax.12`（[版本文件](../../IDAX_sandbox/config/tools-version)） | 共用上游 `envd` 和静态 `busybox`，C 的静态 musl helper 放在只读盘顶层，详见[启动过程](../../IDAX_sandbox/docs/runbook.md#构建) |

### 宿主机系统依赖
- 在 x86-64 Linux 上构建，使用 Python 3.11 或更高版本（需支持 `tarfile` 的 `data` 解包过滤器）。准备 `git`、`curl`、`ripgrep`、`binutils`、`util-linux`、`clang`、`gcc`、`make`、`pkg-config`、`musl-tools`、`libelf-dev`、`libssl-dev`、`flex`、`bison`、`cpio`、`e2fsprogs` 和 `zstd`。
- 运行 VM 需要 `root` 或免密 `sudo -n`，以及 KVM、`ublk`、TUN、网络 namespace、`iptables` 和 cgroup v2。PFN 校准要求能读取 `pagemap`，持久性校验需要 `strace`。历史实验和镜像准备按需使用嵌套 KVM、`busybox-static`、`qemu-system-x86`、`qemu-utils`、`docker`、`jq` 和 `umoci`。

A 的标准宿主部署与 KVM 扩展宿主对照应分开记录。C 需要 `KVM_IDAX_SOURCE`，可在已有扩展宿主或带补丁的嵌套 L1 上运行。历史 L1 镜像步骤仅在需要嵌套实验时执行。

---

## 2. 独立文件系统 `idaxfs/` 完整构建

在仓库根目录先准备独立的 AgentENV 依赖，随后进入 `idaxfs/` 完成全栈构建：

```bash
# 0. 从上游源码准备独立存储依赖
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
  --manifest-path vendor/agentenv/Cargo.toml \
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
从仓库根目录运行。可直接构建沙箱，无需先完成第 2 节。选择可执行、路径中不含空格的目录。构建入口优先使用本机已安装的 [`idaxfs/toolchains/rust`](../../idaxfs/toolchains/README.md)。全新检出不含该目录，入口会沿用当前环境的 `PATH`、`CARGO_HOME` 和 `RUSTUP_HOME`。若已有 rustup 且可以联网，可先安装固定版本。

```bash
rustup toolchain install 1.94.0 --profile minimal
rustup target add --toolchain 1.94.0 x86_64-unknown-linux-musl
```

构建会在 `IDAX_sandbox/build/inputs/` 缓存公开输入。完全离线构建时，将 `IDAX_INPUTS` 设为装有[来源锁](../../IDAX_sandbox/config/sources.lock.json)中 8 个原始文件的绝对目录，缺件时脚本会提示文件名。另需提前安装上述工具链和目标，并为相应平台备好 Cargo 的 registry 和 Git 依赖缓存。可设 `CARGO_NET_OFFLINE=true` 禁止 Cargo 联网。两套构建各有独立输出目录，集成内核使用项目保存的基础配置。

```bash
bash IDAX_sandbox/scripts/build.sh --flavor all
python3 IDAX_sandbox/scripts/build_manifest.py --flavor upstream --verify
python3 IDAX_sandbox/scripts/build_manifest.py --flavor integrated --verify
python3 IDAX_sandbox/scripts/configure.py --backend agentenv-upstream
python3 IDAX_sandbox/scripts/configure.py --backend idax-full
```

单独构建可把 `all` 换成 `upstream` 或 `integrated`。解析本地和下载的归档前先校验[来源锁](../../IDAX_sandbox/config/sources.lock.json)中的 SHA-256。版本 2 的 `build-manifest.json` 把最终可执行文件、内核与 tools 盘摘要计入构建身份。`--verify` 只读复核全部产物，请在计时和控制缓存状态之前运行。启动时逐项核对设备、inode、大小、mtime 和 ctime。不要手工改写旧清单。升级请保留原工作树，用新检出重新构建，真实轨迹的参考复验须使用采样时 A 的构建与配置。

以上命令为原版 AgentENV（A）和完整 IDAX（C）分别生成配置与环境文件。A 的下层直接读默认关闭，DAMON 默认开启。[统一评测](../../evaluation/README.md)使用单独的公平批次配置，启用正文直接 I/O 和 DAMON，离线单测无需 registry。历史实验准备本地镜像时使用 `prepare-registry.sh` 和 `prepare-workload.sh`，原始工作负载盘须另行提供。

### 3.2 二次开发时的增量重编速查
下表用于集成栈开发调试。进入测量前运行 `bash IDAX_sandbox/scripts/build.sh --flavor integrated` 刷新构建清单。

| 修改了哪些文件？ | 增量重编命令（从仓库根目录执行） |
| :--- | :--- |
| **`IDAX_sandbox/src/firecracker/*`** 或 `apply-firecracker.py` | `bash IDAX_sandbox/scripts/build-firecracker.sh` |
| **`IDAX_sandbox/src/agentenv/*`** 或 `apply-agentenv.py` | `source IDAX_sandbox/scripts/env.sh && python3 IDAX_sandbox/scripts/apply-agentenv.py && cargo build --release --locked --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server` |
| **`IDAX_sandbox/src/guest-helper/*` 或 `build-tools.sh`** | 先递增 `IDAX_sandbox/config/tools-version`（避免 AgentENV 命中旧 tools 缓存），再运行 `bash IDAX_sandbox/scripts/build.sh --flavor integrated` 重编 helper 并更新 tools 盘和清单 |
| **`IDAX_sandbox/src/storage/*`** | `source IDAX_sandbox/scripts/env.sh && python3 IDAX_sandbox/scripts/apply-storage.py && cargo build --release --locked --manifest-path IDAX_sandbox/Cargo.toml --target-dir IDAX_sandbox/build/integrated/cargo` |
| **`IDAX_sandbox/src/guest-platform.inc`**、`src/guest/*` 或 `config/guest.config` | `python3 IDAX_sandbox/scripts/apply-guest.py && bash IDAX_sandbox/scripts/build-kernel.sh` |
| **`IDAX_sandbox/scripts/{broker,control,configure}.py`** | 纯 Python 脚本，**无需重编**，重启 `server` 即可生效 |

### 3.3 在带补丁宿主机上直接启动 AgentENV 服务（手动调试）
```bash
# 历史调试模式选择集成构建。调试同栈 OverlayBD 时把 mode 改为 overlaybd。
mode=idax
config=$(python3 IDAX_sandbox/scripts/configure.py --mode "$mode")

export API_ADDR=127.0.0.1:18080
export REGCTL_CONFIG="$PWD/IDAX_sandbox/runtime/regctl.json"
sudo -n -E IDAX_sandbox/build/integrated/cargo/release/server --config "$config"
```

> **运行目录权限与挂载点**
>
> 1. AgentENV 降权后仍需逐级穿过构建和运行目录。矩阵启动器为服务选择 `IDAX_sandbox/` 的所属组。可在该组拥有的专用父目录上设置 `0710`，并保留构建文件的原始权限。使用临时检出时，检查 `mktemp -d` 创建的父目录是否允许该组穿过。
> 2. 矩阵 target 的 `runtime_root` 与 `image_cache_root` 应使用同一挂载点。本地快照与所引用文件依靠硬链接保持 inode 身份，跨挂载点会触发 `EXDEV`。

---

## 4. 仓库结构与发布规范（Git 1 MiB 门禁）

为保证 Git 仓库轻量、可审查且不含构建产物、原始巨型日志或敏感凭证，提交前**务必执行两项自动化检查**：

```bash
# 1. 检查文档链接完整性、Python/Shell 语法与实验路由（从仓库根目录执行）
/usr/bin/python3 idaxfs/scripts/check_layout.py

# 2. 提交前检查暂存区，提交后检查交付树及全部历史
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --index
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --rev HEAD
/usr/bin/python3 idaxfs/scripts/check_git_contents.py --all-history
```

### 核心准入与排除规则
- 每个 Git blob 必须小于 **`1 MiB`**。交付树不得含 `baselines/`、根 `.gitmodules` 或 gitlink。历史提交保留原指针。
- **允许入库**：源码、补丁、轻量测试夹具、文档、图表（SVG/PNG）、汇总 CSV/JSON（如 `idaxfs/performance/data/{README.md,summary.csv,coverage.csv,contract.json,comparison.png,comparison.svg,mechanisms/README.md}` 以及 `IDAX_sandbox/results/paper-eval/` 下的汇总/图表/逐页精简 CSV）；
- **严禁入库**：`build/`、`target/`、`vendor/`、`runtime/`、`results/runs/`、`idaxfs/results/`、磁盘镜像（`.ext4`/`.qcow2`/`.raw`/`.img`）、原始日志（`.log`/`.pstats`）、归档包与本地凭据（`.env`、`.aws/`、`deepseekAPI`）。

---

> **上一篇**：[02. 核心接口与协议手册](02-interfaces-and-protocols.md) · **下一篇**：[04. 测试与验证体系](04-testing-and-verification.md)
