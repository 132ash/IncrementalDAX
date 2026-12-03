# 构建与运行环境（Build Guide）

本文档说明从零构建 **IncrementalDAX（IDAX）** 完整软件栈（修改版 Linux guest/host 内核、QEMU、Rust 存储服务以及对比基线 AgentENV）所需的环境依赖与标准构建命令。

## 1. 软件栈基线与宿主环境要求

### 核心版本基线
- **Linux 内核**：`6.19.9`
- **QEMU**：`8.2.2`
- **Rust 工具链**：`1.94.0`

### 宿主硬件与内核特性要求
- 架构：`x86_64`
- 虚拟化：支持嵌套 KVM（用于 L1 宿主 VM + L2 沙箱 VM 的隔离实验拓扑）
- 内核模块与接口：启用 `ublk`、挂载 `cgroup v2`，并具备宿主机 `pagemap` 读取权限（用于精确采集宿主 PFN 并集）

## 2. 准备工作区与基线依赖

首先初始化 `AgentENV` 子模块，并将 IDAX 实验所需的存储适配补丁应用到固定提交的 AgentENV：

```bash
git submodule update --init baselines/AgentENV
python3 idaxfs/dependencies/prepare_agentenv.py
cd idaxfs
```

## 3. 完整构建流程

以下全部命令均在 `idaxfs/` 目录下执行：

```bash
# 1. 加载构建环境变量
source env.sh

# 2. 安装并切换至固定 Rust 版本
rustup toolchain install 1.94.0 --profile minimal && rustup default 1.94.0

# 3. 准备内核与 QEMU 源码并应用 IDAX 补丁
/usr/bin/python3 linux/idax/prepare.py

# 4. 构建 QEMU (含 IDAX 设备模拟)
bash linux/qemu/build.sh

# 5. 构建 Guest 内核 (基础配置) 与 L1 Host KVM 扩展内核
DAX_BUILD_JOBS=16 bash linux/env/build-kernel.sh basic
DAX_BUILD_JOBS=16 bash linux/host-kvm/build-lab.sh

# 6. 构建 Guest 根文件系统
bash linux/env/build-rootfs.sh

# 7. 构建 IDAX Rust 存储服务 (含 ublk 特性)
cargo build --release --features ublk --bins

# 8. 构建对比基线 AgentENV 持久化 ublk 守护进程
cargo build --release --locked \
  --manifest-path ../baselines/AgentENV/Cargo.toml \
  -p uvm-ublk-daemon \
  --target-dir build/agentenv-durable-target \
  -j 8
```

### 补丁清单说明
执行 `linux/idax/prepare.py` 时，脚本会自动应用以下 5 个核心补丁：
1. `linux-build.patch`：内核构建配置与模块集成；
2. `linux-filesystem.patch`：`ext4` 与 VFS 层的混合页缓存及共享范围挂钩；
3. `linux-memory.patch`：设备内存窗口、紧凑别名与页交接支持；
4. `kvm-source-mapping.patch`：宿主机 KVM 只读来源缺页、EPT 映射与预读提示；
5. `qemu-idax.patch`：QEMU IDAX 设备模拟、只读来源 FD 管理与 `restore ready` 预映射接口。

## 4. 构建调试内核（KASAN / KCSAN）

在排查内存越界、释放后使用（UAF）或并发数据竞争时，可额外构建带检测器的调试内核：

```bash
# 内存错误检测 (KASAN)
bash linux/env/build-kernel.sh kasan

# 并发竞争检测 (KCSAN)
bash linux/env/build-kernel.sh kcsan
```

## 5. 准备性能实验输入

在运行 18 场景端到端性能测试或微基准前，使用以下脚本准备并校验工作负载输入镜像：

```bash
python3 performance/scripts/sparse_agent_prepare.py
python3 performance/scripts/core_agent_prepare.py --verify-only
```
