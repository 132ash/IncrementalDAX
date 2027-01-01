# 构建和复现实验

本页用于开发构建和集成回归。六题实验使用[指定安装和镜像](../../evaluation/setup/README.md)。

## 前提

- x86-64 Linux，root 或可用的 `sudo -n`，KVM、ublk、TUN、网络 namespace、cgroup v2。
- 使用 Rust 1.94.0、`x86_64-unknown-linux-musl` 和 Python 3.11 以上版本。源码和补丁由[来源锁](../config/sources.lock.json)指定。
- 嵌套回归另需 [idaxfs](../../idaxfs/README.md) 的 `runtime/images/guest-root.ext4`。

## 构建

从仓库根目录执行：

```bash
bash IDAX_sandbox/scripts/build.sh --flavor all
python3 IDAX_sandbox/scripts/build_manifest.py --flavor upstream --verify
python3 IDAX_sandbox/scripts/build_manifest.py --flavor integrated --verify
# 当前真实应用评测需要本地 registry
bash IDAX_sandbox/scripts/prepare-registry.sh
```

A 使用 `build/upstream` 中未修改的上游服务、内核、VMM 和 tools。C 使用 `build/integrated` 中的完整 IDAX 构建。当前应用评测中的 B 只设置 guest 后台写回水位，见[开关清单](../../improvements/STATUS.md)。修改集成 helper 时同步递增 `config/tools-version`。

源码解压至 `IDAX_sandbox/vendor/`。集成构建先应用 [AgentENV 存储补丁](../../idaxfs/dependencies/agentenv.patch)，再由 `scripts/apply-*.py` 注入模块。构建自动导出 `IDAX_sandbox/build/integrated/patches/` 供审查，无需再次应用。

在设置冷暖缓存和计时之前运行 `--verify`，按构建清单逐项复核产物的 SHA-256。v2 清单绑定源码归档和制品摘要。改变构建后重新准备两种镜像。历史回执保留当时的构建 ID，跨版本重放应记录本次清单并单列结果。

C 的 `idax-guest` 位于只读 tools 盘顶层，只有 `/agentenv` 子目录绑定进用户根盘。`init` 在卸载旧根之前打开 helper，`pivot-init` 在 `/run` 就绪且存在 `/dev/idax-control` 时经该描述符启动常驻进程，随后关闭父进程的描述符。原生快照恢复沿用常驻进程并重新连接 VSOCK。

集成 tools `0.1.0-idax.12` 在挂载用户盘前把两个 virtio 盘的 `read_ahead_kb` 和 guest 的 `vm.percpu_pagelist_high_fraction` 都设为 128。启动脚本写入并回读，矩阵在 VM 内核验，连续性用例检查孙分支。这些设置仅用于 C。两套后端的实测参数见[回放说明](../../evaluation/workloads/runner/README.md#调整-a-的读取与回收策略)。


## 按需使用嵌套宿主

嵌套回归由 QEMU 提供独立宿主，内部用 Firecracker 启动被测客机。压缩回归从[输入清单](../../evaluation/workloads/inputs.py)读取当前 Xarray 镜像，要求本地镜像仓库可用。

```bash
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase overlay_lifecycle
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase shared_mapping
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase idax_lifecycle
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase snapshot_isolation
python3 IDAX_sandbox/tests/source_identity.py
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase compaction
```

## 在已有带补丁宿主机运行服务

```bash
# 使用集成构建手工调试。切换 OverlayBD 时将 mode 改为 overlaybd。
mode=idax
config=$(python3 IDAX_sandbox/scripts/configure.py --mode "$mode")
export API_ADDR=127.0.0.1:18080
export REGCTL_CONFIG="$PWD/IDAX_sandbox/runtime/regctl.json"
sudo -n -E IDAX_sandbox/build/integrated/cargo/release/server --config "$config"
```

认证仍使用 AgentENV 的 API key 和 `aenv` credentials。两种 `--mode` 配置都关闭 Firecracker pool、ublk pool、DAMON、P2P、后台下载、内存压缩和 PCI，要求正文 O_DIRECT。历史调试默认关闭镜像 GC，可用 `IDAX_IMAGE_GC=on` 开启。矩阵独立管理镜像 GC，并从 VMM 读取空闲页报告状态。`--allow-unpatched-host` 仅供开发诊断，不可作为正式 PFN 或 source-hints 验收证据。

AgentENV 会缩减子进程 capabilities，服务所属组须能穿过构建目录和运行路径的所有父目录。本地 `--mode` 可通过 `IDAX_SANDBOX_RUN_ROOT` 指定工作根目录。矩阵通过 target 的 `runtime_root` 与 `image_cache_root` 指定同一挂载点下的两个目录。

来源目录、工作目录和本机 snapshot repository 必须位于同一文件系统。跨文件系统 hardlink 返回 EXDEV，捕获/恢复失败，不复制来源来掩盖 inode 改变。M1 不支持服务重启后重建全局租约、跨节点迁移、IDAX 附加盘、pool、DAMON 或旧版本快照格式互通。

## 有针对性的内存单元测试

```bash
source IDAX_sandbox/scripts/env.sh
export CARGO_TARGET_DIR="$IDAX_SANDBOX_ROOT/build/integrated/firecracker-target"
export CFLAGS_x86_64_unknown_linux_musl="-I$IDAX_SANDBOX_ROOT/build/integrated/musl-include"
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_discarded_zero_and_untracked_reuse -- --exact
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_dirty_memory_ranges -- --exact
```

第一个测试确保报告后未经软件 dirty 标记的真实写入不会被导出为 ZERO；第二个覆盖非连续 GPA 区域到连续 RAM image offset 的映射。实际 guest 页复用和四路 fork 仍以 P3 为准。
