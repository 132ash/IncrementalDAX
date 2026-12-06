# 构建和复现实验

本目录是独立移植工作区。`idaxfs/` 和 `baselines/AgentENV/` 是输入，不在原目录上应用集成补丁。测试使用现有 `aenv` CLI 和 HTTP API；内部 Unix socket 只用于存储控制和测量。

## 前提

- x86-64 Linux，root 或可用的 `sudo -n`，KVM、ublk、TUN、网络 namespace、cgroup v2。
- 当前仓库的 IDAX Linux 6.19.9 源码及 Host KVM source-mapping 补丁、Round 3/4 guest driver、AgentENV 本地存储改动。
- 已有 `idaxfs/build/kernel-basic/.config`、`idaxfs/build/kernel-native-host/.config`、`idaxfs/runtime/images/guest-root.ext4`。后者只用于启动受控的嵌套宿主机。
- 仓库工具链 `idaxfs/toolchains/rust` 中的 Rust 1.94.0；系统构建依赖包括 clang、make、gcc、musl-tools、libelf-dev、libssl-dev、flex、bison、cpio、e2fsprogs、busybox-static、qemu-system-x86、qemu-utils、Docker、iptables、curl、jq、umoci、zstd。
- P4 使用已有 `idaxfs/build/sparse-agent-fixtures/xarray-6992/base.ext4` 和仓库冻结 Agent 轨迹。此文件是实验输入，不在本移植中重新生成或改写。

## 构建

从仓库根目录执行：

```bash
bash IDAX_sandbox/scripts/build.sh
bash IDAX_sandbox/scripts/prepare-registry.sh
bash IDAX_sandbox/scripts/prepare-workload.sh
```

`prepare.py` 复制当前 AgentENV/Linux 工作树，保留本地修改；已有 vendor 目录不会被 reset。Firecracker 固定在 `90288c397d6d3fa576f9d367d997bdeebf835f10`。四个 `apply-*.py` 在隔离副本内生成集成，并更新 `patches/`。新增模块的源文件保存在 `src/`，构建脚本将它们复制到对应 vendor 路径；不能只应用 `.patch` 而遗漏模块。

AgentENV 原有的未提交 native 存储输入已保存为 `patches/agentenv-native-input.patch`。从干净的固定子模块提交开始时，`prepare.py` 会在隔离副本中重放它；已有完整补丁时直接复用，遇到不匹配改动则保留文件并报错。无需向 AgentENV 子模块远端发布额外提交。

`prepare-assets.sh` 从已记录的 AgentENV 容器镜像抽取 regctl、OverlayBD 转换工具、tools 盘中的 envd 和带 runit applet 的静态 busybox。容器内的 6.1 内核和 Firecracker 二进制不参与实验。可用 `IDAX_ENVD_BINARY`、`IDAX_BUSYBOX_BINARY` 指定本地静态工具；镜像来源可通过 `IDAX_ASSET_IMAGE` 指定。

新内核、tools.ext4 和 VMM 分别位于 `build/kernel/vmlinux`、`build/tools.ext4`、`build/firecracker-target/x86_64-unknown-linux-musl/release/firecracker`。host bzImage 在 `build/kernel-host/arch/x86/boot/bzImage`。修改 helper 后应递增 `config/tools-version`，避免 AgentENV 命中旧 tools 版本缓存。

## 正式验收

物理宿主机当前没有 `KVM_IDAX_SOURCE`，因此正式测试在专用嵌套宿主机内进行。QEMU 仅启动这台带补丁的宿主机；所有被测 AgentENV 沙箱均运行 Firecracker。无需替换物理机内核。

```bash
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p0
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p1
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p2
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3
python3 IDAX_sandbox/tests/source_identity.py
sudo -n python3 IDAX_sandbox/scripts/benchmark.py
python3 idaxfs/scripts/check_git_contents.py --all-history
```

提交前可运行 `python3 idaxfs/scripts/check_git_contents.py --index` 检查暂存内容。该检查与 `.gitignore` 同时排除 sandbox 的 build/vendor/runtime/target、原始 runs、磁盘、归档和日志，并限制单个 Git blob 不超过 1 MiB。`improvements/` 中的计划、源码及精简结果可正常提交。

P0–P3 每次建立独立的 8 GiB/8 vCPU 宿主机。P4 使用 24 GiB/16 vCPU、64 GiB scratch，沙箱各为 2 vCPU/2 GiB。每个实验结束自动关闭外层 VM 并删除其临时磁盘，结果复制到 `results/runs/lab-*/`，摘要在 `results/p*-lab.json`。

`benchmark.py` 当前按本机拓扑选择 socket 0 上的 16 个物理核，设置这些核心及其 SMT sibling 的 cpufreq min=max=2 GHz，关闭 KSM，固定外层 VM 的 CPU affinity，最后恢复原设置。换机器时先调整该脚本的 CPU 列表和可用频率。不要同时运行多个 benchmark 实例。每轮先完成两种镜像格式的一次性转换，再按 OverlayBD→IDAX、IDAX→OverlayBD 的顺序各测一次；每次开始前仅清空专用嵌套宿主机页缓存。

原始结果包含逐页映射、串口/server 日志、每条工具调用的 stdout/stderr、最终补丁和阶段内存采样。它们体积较大，保留在本地但不进入 Git；`results/evidence/` 保存可审查的逐页 CSV，`results/` 保存摘要。时间戳目录使用 UTC，报告使用北京时间。

## 在已有带补丁宿主机运行服务

```bash
python3 IDAX_sandbox/scripts/configure.py --mode idax
# 切换原 OverlayBD 路径只需改为 --mode overlaybd，并重启服务。
export API_ADDR=127.0.0.1:18080
export REGCTL_CONFIG="$PWD/IDAX_sandbox/runtime/regctl.json"
sudo -n -E IDAX_sandbox/build/cargo/release/server \
  --config "$PWD/IDAX_sandbox/runtime/idax.toml"
```

认证仍使用 AgentENV 原有的 API key / `aenv` credentials。两种配置都明确关闭 Firecracker pool、ublk pool、DAMON、镜像 GC、P2P 和后台下载，启用 dirty tracking/free-page reporting，关闭内存压缩、PCI，正文 O_DIRECT。`--allow-unpatched-host` 仅供开发诊断；该模式不能作为正式 PFN/source-hints 验收。

AgentENV 会缩减子进程 capabilities，因此所有运行路径的父目录都必须可遍历。当前 `/home/shao` 权限是 750，物理机开发服务使用专用 bind mount `/tmp/idax-m1-shao` 并设置 `IDAX_SANDBOX_RUN_ROOT`；正式 lab 在 `/mnt/IDAX_sandbox` 下，不受此问题影响。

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
export CARGO_TARGET_DIR="$IDAX_SANDBOX_ROOT/build/firecracker-target"
export CFLAGS_x86_64_unknown_linux_musl="-I$IDAX_SANDBOX_ROOT/build/musl-include"
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_discarded_zero_and_untracked_reuse -- --exact
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_dirty_memory_ranges -- --exact
```

第一个测试确保报告后未经软件 dirty 标记的真实写入不会被导出为 ZERO；第二个覆盖非连续 GPA 区域到连续 RAM image offset 的映射。实际 guest 页复用和四路 fork 仍以 P3 为准。
