# M1.5 fork 实验

本目录保存按计划执行的观测、优化对照与回归。`results/m1-baseline/` 是更新前的 M1 摘要，`results/phase1/` 保存仅加计时的完整 Xarray 回放，`results/phase3/` 保存正式两轮交替回放。原始日志、磁盘和工具输出不进入 Git。

从仓库根目录运行：

```bash
source IDAX_sandbox/scripts/env.sh
python3 IDAX_sandbox/scripts/apply-agentenv.py
cargo build --release --locked --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server

# 仅计时基线（脚本显式选择 legacy 重连策略）。
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/M1.5_fork/experiment/results/phase1 \
  --test-script improvements/M1.5_fork/experiment/scripts/workload.py

# 定位重连内部超时，并在同一实验宿主机内先 legacy、后 fast 对照。
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/M1.5_fork/experiment/results/ab \
  --test-script improvements/M1.5_fork/experiment/scripts/ab.py

# 固定 fast 重连，对比原 16 MiB 与 128 KiB 预填预算。
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/M1.5_fork/experiment/results/budget-ab \
  --test-script improvements/M1.5_fork/experiment/scripts/budget_ab.py

# 正式对照：R1 OverlayBD→IDAX，R2 IDAX→OverlayBD。
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/M1.5_fork/experiment/results/phase3 \
  --test-script improvements/M1.5_fork/experiment/scripts/verify.py

python3 IDAX_sandbox/improvements/M1.5_fork/experiment/scripts/analyze.py \
  IDAX_sandbox/improvements/M1.5_fork/experiment/results/phase1
python3 IDAX_sandbox/improvements/M1.5_fork/experiment/scripts/analyze.py \
  IDAX_sandbox/improvements/M1.5_fork/experiment/results/phase3

sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 \
  --output-dir IDAX_sandbox/improvements/M1.5_fork/experiment/results/regression
python3 IDAX_sandbox/tests/source_identity.py
```

`sudo` 创建的结果需交还工作区用户后再运行分析，例如 `sudo -n chown -R "$(id -u):$(id -g)" IDAX_sandbox/improvements/M1.5_fork/experiment/results`。

`IDAX_VSOCK_RECONNECT=fast|legacy` 默认 `fast`，仅作用于捕获后父/子重连。`legacy` 保留 2 秒 transport handshake、1 秒 status timeout、50 ms 固定重试；`fast` 从 20 ms 尝试预算和 2 ms 重试间隔起步，逐步增至 250 ms / 20 ms。总体重试仍有 30 秒截止时间，每次必须重新完成握手与 status，再沿原路径校验事务和 root generation 后才能解冻。初次启动 helper 使用原策略。

`IDAX_RESTORE_PREFAULT_BYTES` 默认 `131072`（128 KiB），限制每 VM 的恢复期同步 EPT 预填总量。`16777216` 恢复 M1 的 16 MiB 总预算；0 表示全部按需，必须为页对齐且不超过 16 MiB。来源、窗口 VMA 和 hint 元数据均完整恢复；只限制可选的同步 EPT 准备。修改 Firecracker 模块后先执行 `bash IDAX_sandbox/scripts/build-firecracker.sh`。

实验沿用 [M1 运行前提](../../../docs/runbook.md)：本机 registry、已冻结的 Xarray fixture、同一 6.19.9 内核、O_DIRECT 和 durable FLUSH、2 GHz、KSM/pool/DAMON/GC 均关闭。CPU 频率和 KSM 在 `benchmark.py` 的 `finally` 中恢复。

`IDAX_FORK_TIMELINE` 指定可选 JSONL 路径。Rust 使用 `clock_gettime(CLOCK_MONOTONIC)`，Python 使用 Linux 上的 `time.monotonic_ns()`，各子进程共用 L1 宿主机时钟。JSONL 在专用实验磁盘上追加，实验结束才复制到外部结果目录。原始区间和起止时间均保留。

六阶段表使用最后就绪子分支的耗时，不能把三个子分支相加。实际 FD 登记发生在 `load_snapshot` 之后：表中将其归入第三项，将 `load_snapshot` 和 `restore-ready` 归入第四项；时间线图保留真实顺序。`other_ms` 记录 API、构造对象、调度间隙等未纳入六阶段的余量。内部嵌套计时只用于归因，不重复计入合计。
