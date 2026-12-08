# Rust broker 实验与复现

本目录独立保存进程内 broker、合并 native 启动及 B1–B3 的验证。原始 `results/**/runs/` 被忽略；失败样本保留，新实验使用新输出目录。[报告](report.md)、[验证结果](validation-final.json)、[构建与补丁检查](checks-final.json)、[Phase 2 默认值依据](decision.json)由实际运行数据生成。

## 默认值与回退

| 设置 | 默认 | 行为 |
| --- | --- | --- |
| `IDAX_BROKER_IMPL` | `rust` | `rust` 为 server 内部控制器；`python` 使用原有 `config.broker` |
| `IDAX_NATIVE_COMBINED_START` | `on` | Rust broker 使用一个 `native-serve-hybrid` 进程及 ready pipe；`off` 保留 init + serve 和文件轮询 |
| `IDAX_BROKER_READY_POLL` | `on` | 分离启动时 1–8 ms 退避；`off` 为 20 ms；合并启动通过管道通知 |

其余全部开关沿用 [fork_compact 默认策略](../../fork_compact/experiment/README.md)：reply/handoff/bundle batch、retired bindings、binding drain 和 NativeGC 默认 on，pre-freeze sync 默认 off，native queues=1，restore prefault=131072，VSOCK reconnect=fast。GC/compaction/FLUSH/O_DIRECT 和外部 CLI/HTTP API 未变。

`IDAX_NATIVE_COMBINED_START` 仅影响 Rust broker；Python 脚本保持逐字节不变。Rust 配置不再要求 `idax_broker`，运行沙箱不调用 Python；测试和配置生成脚本仍使用 Python。未知 broker 值及非法 on/off 设置报错。

## 构建与本地门禁

从仓库根目录运行，先确保已有 vendor、内核、tools `.10`、workload 和本地 registry。全量准备见 [runbook](../../../docs/runbook.md)。本轮不需要重编 guest/VMM 或改变 tools 版本。

```bash
source IDAX_sandbox/scripts/env.sh
python3 IDAX_sandbox/scripts/apply-storage.py
python3 IDAX_sandbox/scripts/apply-agentenv.py
cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
cargo build --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
cargo build --release --locked --offline --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server
python3 IDAX_sandbox/tests/fork_compact.py
python3 IDAX_sandbox/tests/source_identity.py
```

`apply-storage.py` 通过 `scripts/native_runtime.py` 生成 `build/native-support/native.rs`，以只读方式复用 idaxfs 输入。新命令与 ready pipe 的集成出现在 `patches/storage.patch`；broker 源文件由 `apply-agentenv.py` 复制并注册。不能只应用 patch 而遗漏新模块或生成步骤。

`native-serve-hybrid DIR SIZE --block-root ROOT [QUEUES] [--ready-fd FD]` 在同一个 native.lock 下初始化并服务。ready-fd 是可选的只写管道，保持 ublk.json 诊断文件；broker 将 CLOEXEC 写端经 stdio 映射到子进程 fd 0，日志仍使用 stdout/stderr。

## 真实嵌套 VM 回归

下列命令必须串行；每次复测改变输出目录。`lab.py` 和 `benchmark.py` 新增可重复 `--env IDAX_NAME=VALUE`，在启动 L1 服务前显式设置实验变量；宿主 shell 的任意环境不会被隐式带入 VM。

```bash
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p2 --test-script improvements/rust_broker/experiment/scripts/p2_audit.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/p2-new
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/p3-new
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --env IDAX_NATIVE_COMBINED_START=on --test-script tests/p3_compact.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/compact-on-new
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --env IDAX_NATIVE_COMBINED_START=off --test-script tests/p3_compact.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/compact-off-new
```

P2 audit 调用未修改的 P2，并补充服务 FD、Python broker 进程和正文 O_DIRECT 证据。P3、C1–C3 脚本直接复用。C3 使用真实 vmsplice/GUP pin，保持私有 COW 数据，先保留退休绑定、释放 pin 后再回收。

如需在 P3/C1–C3 的逐页观测点同时记录 live Python 进程和正文 FD 标志，将 P3 的 `--test-script` 设为 `improvements/rust_broker/experiment/scripts/p3_audit.py`，将压缩用例的 `--test-script` 设为 `improvements/rust_broker/experiment/scripts/compact_audit.py`。这些 wrapper 调用原测试并补充只读审计，未改写原测试脚本；正式证据分别保存在 `p3-audit`、`combined-compact-audit`、`separate-compact-audit`。

## 受控性能矩阵

统一 Socket 0 16 个物理核、2.0 GHz、KSM/pool/DAMON off、4 并发/7 分支，沿用冻结轨迹和 `IDAX_REPLAY_DRAIN_HEAD=1`。每配置前清页缓存，两轮反序；所有 cell 串行，不能与构建或其他 VM 实验重叠。runner 拒绝覆盖既有结果，`--suffix=-repeat` 可保留重跑记录。

```bash
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/run_matrix.py b2 --suffix=-new
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/run_matrix.py --combined on b1-xarray b1-sphinx b1-prettier b1-late b3-generations b3-selective --suffix=-new
```

| Cell | 内容 |
| --- | --- |
| phase1-prefix | Xarray 原始前缀，Python/Rust 各一次，仅用于初步拆解 |
| b2 | Rust 分离/合并启动，Xarray 前缀 + early fork，2 轮反序 |
| b1-xarray / b1-sphinx / b1-prettier | OverlayBD / Python / Rust，同二进制各 2 轮完整回放 |
| b1-late | Xarray 同上，late 前不执行 snapshot |
| b3-generations | 原 F2 GC + selective compact，12 代 × 2 轮 |
| b3-selective | 原 F3 selective / full-suffix，2 轮反序 |

普通 `Runtime::call()` 不经过诊断 socket。所有同步 broker I/O 使用 blocking worker；GC 事务保护留在 worker 内，调用超时不能提前释放；停止时 quiesce 防止最后一个异步持有者晚于工作目录删除。诊断 listener、VSOCK 和 native 子进程由 Runtime 一起清理。

计时事件沿用原名。`broker_native_ready` 使用 `native_ready_ns`，合并模式的 `broker_native_init` 使用 `native_init_ns`，`combined_total_ns` 保留完整 spawn-to-ready 时间。`child_storage_broker` 保留原有宽区间，包含后续准备和异步调度等待；不能当作纯 broker 工作时间。

## 汇总、图表与发布检查

正式 cell 名称按上表；带后缀的复测应独立统计，不覆盖原样本。分析器目前汇总正式名称；临时 cell 可直接查看其 p4-lab.json。B1/B3 的大 JSON 会转为小摘要，未修改的完整 JSON 移到该 cell 的 ignored runs，`detail_report` 指向原件。

```bash
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/analyze.py --compact
python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/checks.py
python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/report.py
python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/checks.py
python3 idaxfs/scripts/check_git_contents.py --index
```

`analyze.py --no-figures` 可轻量查看已完成 cell；未完成矩阵时 `complete=false`，不生成成功结论。`checks.py` 连续两次验证 apply 幂等性，并检查真实 index 以及含全部拟交付 sandbox 改动的临时 index；原暂存区保持不变。报告依赖检查结果，生成报告后再执行一次检查，覆盖完整交付文件集。原始日志、磁盘、PFN 逐页文件和工具归档留在 runs。CSV/SVG/报告单文件严格小于 1 MiB。

所有中位数上升项都进入 `b1-comparison.csv` 和 `validation-final.json`；正确性通过与“全部指标零退化”分别报告。`b1-reconnects.csv`、`b1-tools.csv` 保留重连及工具分段数据，`b3-convergence.svg` 展示两轮 12 代曲线与历史 Python 参考。首个 registry 未启动的 P2 失败、首次 C3 的 GC 结束竞态和修复后的重跑均保留，不删除异常样本。

后续针对 `b1-reconnects.csv` 暴露的 180 ms VSOCK 指数翻倍悬崖，在 `src/agentenv/broker.rs` 中将 `fast` 重连改为单次 attempt 共享截止时间 + 平坦探测序列 `[15, 15, 20, 25, 35, 50, 100, 250] ms`（保留全部安全不变量与 30 秒总上限），完成 `p3-vsock` 审计及四组独立 B1-vsock 复测（`b1-xarray-vsock`、`b1-sphinx-vsock3`、`b1-prettier-vsock2`、`b1-late-vsock`），汇总见 [b1-vsock-runs.csv](b1-vsock-runs.csv)、[b1-vsock-medians.csv](b1-vsock-medians.csv) 与 [report.md](report.md#后续补丁vsock-共享截止时间与平坦重连预算b1-vsock)。
