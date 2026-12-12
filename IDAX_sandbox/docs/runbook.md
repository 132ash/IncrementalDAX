# 构建和复现实验

本目录是独立移植工作区。上游与集成构建按[来源锁](../config/sources.lock.json)各自准备源码。测试使用现有 `aenv` CLI 和 HTTP API；内部 Unix socket 只用于存储控制和测量。

## 前提

- x86-64 Linux，root 或可用的 `sudo -n`，KVM、ublk、TUN、网络 namespace、cgroup v2。
- 准备 rustup、Rust 1.94.0、`x86_64-unknown-linux-musl` target 和 Python 3.11 以上版本。全新检出不含工具链。参见[编译依赖与离线构建](../../docs/implementation/03-build-and-environment.md)。
- 集成构建使用锁定的 Linux 6.19.9 源码及仓库中的 Host KVM source-mapping 补丁、Round 3/4 guest driver 和 AgentENV 存储补丁。
- 历史 M1 嵌套宿主实验需要 `idaxfs/runtime/images/guest-root.ext4`。其中 P4 使用已有的 `idaxfs/build/sparse-agent-fixtures/xarray-6992/base.ext4` 和冻结 Agent 轨迹。工作负载盘在准备阶段以只读方式挂载。

## 构建

从仓库根目录执行：

```bash
bash IDAX_sandbox/scripts/build.sh --flavor all
python3 IDAX_sandbox/scripts/build_manifest.py --flavor upstream --verify
python3 IDAX_sandbox/scripts/build_manifest.py --flavor integrated --verify
# 仅在需要准备本地历史工作负载时执行以下两项
bash IDAX_sandbox/scripts/prepare-registry.sh
bash IDAX_sandbox/scripts/prepare-workload.sh
```

A 使用 `build/upstream` 中未修改的上游服务、内核、VMM 和 tools。C 使用 `build/integrated` 中的完整 IDAX 构建。暂缓测试的 B 采用上游构建，仅将 guest 内核换成 C 的内核。修改集成 helper 时同步递增 `config/tools-version`。

源码解压至 `IDAX_sandbox/vendor/`。集成构建先应用 [AgentENV 存储补丁](../../idaxfs/dependencies/agentenv.patch)，再由 `scripts/apply-*.py` 注入模块。构建自动导出 `IDAX_sandbox/build/integrated/patches/` 供审查，无需再次应用。

在设置冷暖缓存和计时之前运行 `--verify`，按构建清单逐项复核产物的 SHA-256。旧清单与历史构建保留在原工作树，升级时从独立检出重新构建。参考复验时 A 的构建和配置必须与采样时一致。

C 的 `idax-guest` 位于只读 tools 盘顶层，只有 `/agentenv` 子目录绑定进用户根盘。`init` 在卸载旧根之前打开 helper，`pivot-init` 在 `/run` 就绪且存在 `/dev/idax-control` 时经该描述符启动常驻进程，随后关闭父进程的描述符。原生快照恢复沿用常驻进程并重新连接 VSOCK。

集成 tools `0.1.0-idax.12` 在挂载用户盘前把两个 virtio 盘的 `read_ahead_kb` 和 guest 的 `vm.percpu_pagelist_high_fraction` 都设为 128。启动脚本写入并回读，矩阵在 VM 内核验，连续性用例检查孙分支。这些设置仅用于 C，原因见[历史实测](../improvements/evaluation_setup/report.md)。

[回放矩阵](../../evaluation/rollout/README.md)默认运行 A/C。A 的根盘下层直接读默认关闭，DAMON 默认开启。可用 `--a-direct-io on`、`--a-damon off` 分别调整，具体范围和配置字段见[参数说明](../../evaluation/rollout/README.md#调整-a-的读取与回收策略)。

## 历史 M1 嵌套宿主验收

M1 验收时物理宿主机缺少 `KVM_IDAX_SOURCE`，由 QEMU 启动带补丁的专用嵌套宿主机。所有被测 AgentENV 沙箱均运行 Firecracker。已提供该能力的物理宿主机可直接运行[同宿主 A/C 矩阵](../../evaluation/rollout/README.md)。

```bash
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p0
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p1
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p2
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3
python3 IDAX_sandbox/tests/source_identity.py
sudo -n python3 IDAX_sandbox/scripts/benchmark.py
python3 idaxfs/scripts/check_git_contents.py --all-history
```

提交前可运行 `python3 idaxfs/scripts/check_git_contents.py --index` 检查暂存内容。该检查与 `.gitignore` 同时排除 sandbox 的 build/vendor/runtime/target、原始 runs、磁盘、归档和日志。每个 Git blob 必须小于 1 MiB。`improvements/` 中的计划、源码及精简结果可正常提交。

P0–P3 每次建立独立的 8 GiB/8 vCPU 宿主机。P4 使用 24 GiB/16 vCPU、64 GiB scratch，沙箱各为 2 vCPU/2 GiB。每个实验结束自动关闭外层 VM 并删除其临时磁盘，结果复制到 `results/runs/lab-*/`，摘要在 `results/p*-lab.json`。

`benchmark.py` 当前按本机拓扑选择 socket 0 上的 16 个物理核，设置这些核心及其 SMT sibling 的 cpufreq min=max=2 GHz，关闭 KSM，固定外层 VM 的 CPU affinity，最后恢复原设置。换机器时先调整该脚本的 CPU 列表和可用频率。不要同时运行多个 benchmark 实例。每轮先完成两种镜像格式的一次性转换，再按 OverlayBD→IDAX、IDAX→OverlayBD 的顺序各测一次；每次开始前仅清空专用嵌套宿主机页缓存。

原始结果包含逐页映射、串口/server 日志、每条工具调用的 stdout/stderr、最终补丁和阶段内存采样。它们体积较大，保留在本地但不进入 Git；`results/evidence/` 保存可审查的逐页 CSV，`results/` 保存摘要。时间戳目录使用 UTC，报告使用北京时间。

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

AgentENV 会缩减子进程 capabilities，服务所属组须能穿过构建目录和运行路径的所有父目录。历史 `--mode` 可通过 `IDAX_SANDBOX_RUN_ROOT` 指定工作根目录。矩阵通过 target 的 `runtime_root` 与 `image_cache_root` 指定同一挂载点下的两个目录。

来源目录、工作目录和本机 snapshot repository 必须位于同一文件系统。跨文件系统 hardlink 返回 EXDEV，捕获/恢复失败，不复制来源来掩盖 inode 改变。M1 不支持服务重启后重建全局租约、跨节点迁移、IDAX 附加盘、pool、DAMON 或旧版本快照格式互通。

## M1.5 恢复路径开关与独立实验

实验入口及逐阶段时间线见 [M1.5 实验说明](../improvements/M1.5_fork/experiment/README.md)。`lab.py` / `benchmark.py` 的 `--output-dir` 可以把摘要和原始 runs 放入指定的 sandbox 子目录；`--test-script` 选择 sandbox 树内的实验脚本。`summarize.py --results-dir` 汇总该目录，不覆盖 M1 基线。

- `IDAX_VSOCK_RECONNECT=fast`（默认）：捕获后重连采用短初始尝试预算与退避；`legacy` 恢复 M1 的 1 秒 status timeout 和 50 ms 固定重试。两者都必须完成事务/root generation 校验后才能解冻。
- `IDAX_RESTORE_PREFAULT_BYTES=131072`（默认）：每 VM 恢复时最多同步预填 128 KiB，全部来源、窗口 VMA、hint 元数据仍恢复，剩余页按需加载。`16777216` 恢复原 16 MiB 上限，0 禁止同步预填；必须页对齐且不超过 16 MiB。
- `IDAX_FORK_TIMELINE=/absolute/path.jsonl`：可选的跨进程 CLOCK_MONOTONIC 阶段记录，输出路径父目录必须已存在且可写。它只记录时间，未启用时不产生文件。

这些变量在启动 AgentENV server 时设置，由 broker 继承；lab 内的专用实验脚本显式设置对照策略。修改 Firecracker 模块后重跑 `build-firecracker.sh`，修改 AgentENV 计时模块后重跑 `apply-agentenv.py` 与 server 构建；本轮未修改 guest helper，无需变更 tools 版本。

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
