# IDAX / Firecracker `rust_broker` 执行计划：进程内 Rust Broker 与零冷启动子沙箱存储就绪

本计划基于已完成并验收的 **`fork_compact`（commit `3af0a2e9`，tools `0.1.0-idax.10`）** 制定，目标是**彻底消除每沙箱冷启动 `python3 scripts/broker.py` 带来的 ~100–114 ms 延迟开销与额外 Python 进程内存占用**，同时**严守零性能退化与零正确性妥协**。

请 Codex **按 Phase 1 → Phase 2 → Phase 3 → Phase 4 连续执行**，每阶段满足硬核铁证后再推进，最后一次性输出完整报告、CSV 摘要、图表与验证记录。

---

## 0. 问题现场与精确基线（来自 `fork_compact` `f1-captures.csv`）

在 `fork_compact` 解决 VSOCK 短写与交接串行化之后，Xarray `early fork` 的捕获阶段 `capture_ns`（`403.2 ms`）已**快于 OverlayBD**（`443.8 ms`），但端到端 `early fork` 仍比 OverlayBD 慢 `+10.07% 至 +32.21%`，且 `late fork` 在 Sphinx（`+8.63%`）和 Prettier（`+0.65%`）上仍未全面反超。精确拆解 `f1-captures.csv`（两轮中位数，单位 `ms`）显示核心瓶颈在 `child_storage_broker`：

| 仓库与操作 | `fork_wall`（OBD vs IDAX） | `capture`（OBD vs IDAX） | `child_storage_broker`（OBD vs IDAX） | IDAX 内部实际工作（`clone` + `init` + `ready`） | **纯 Python 冷启/同步开销** |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Xarray `early`** | `781.1` vs `859.7`（`+78.6`） | `443.8` vs **`403.2`** | `76.2` vs `150.9` | `5.2 + 7.8 + 24.0 = 37.0` | **`~113.9 ms`** |
| **Xarray `late`** | `867.8` vs `679.2`（`−188.6`） | `550.3` vs **`299.6`** | `47.3` vs `89.5` | `5.1 + 7.7 + 19.9 = 32.7` | **`~56.8 ms`** |
| **Sphinx `early`** | `591.3` vs `761.4`（`+170.1`） | `257.9` vs `290.8` | `71.9` vs `147.1` | `4.9 + 7.8 + 24.0 = 36.7` | **`~110.4 ms`** |
| **Sphinx `late`** | `499.3` vs `542.3`（`+43.0`） | `259.4` vs **`189.4`** | `18.5` vs `89.7` | `5.0 + 8.0 + 20.0 = 33.0` | **`~56.7 ms`** |
| **Prettier `early`** | `629.0` vs `831.6`（`+202.6`） | `278.5` vs `313.5` | `58.5` vs `136.3` | `5.5 + 8.5 + 19.9 = 33.9` | **`~102.4 ms`** |
| **Prettier `late`** | `734.5` vs `739.3`（`+4.8`） | `374.0` vs **`315.6`** | `85.6` vs `90.8` | `5.9 + 9.2 + 20.0 = 35.1` | **`~55.7 ms`** |

**根因非常明确**：
1. [`src/agentenv/idax.rs`](../../src/agentenv/idax.rs) 第 113–156 行每次启动/恢复沙箱时，先写 `idax-config.json`，再通过 `spawn_tokio_command_scoped` **拉起一个全新的 `python3 scripts/broker.py` 进程**；3 路并发 `fork` 同时冷启 3 个 Python 解释器并加载标准库、等待其完成 `atomic(idax-ready.json)`（含 `fsync` + 目录 `fsync`）再由 Rust 轮询读回——在 2 GHz 锁频 L1 宿主上消耗 **`102–114 ms`**（热页缓存的 `late` 仍消耗 **`56–58 ms`**）；
2. 同时，每个存活沙箱长期驻留 1 个 `python3` 进程（4 并发 = 4 个 Python 解释器驻留服务 `cgroup`），白白增加物理内存与 `cgroup memory.peak`；
3. 此外，每个子沙箱内部还串行启动了**两次** `idax-native` 子进程：`native-init-hybrid`（`~7.8–9.2 ms`）+ `native-serve`（`~20–24 ms`，其中含 `1–8 ms` 轮询 `ublk.json`）。

**架构决策：进程内 Rust Broker（替代每沙箱 Python 进程，保留 `broker.py` 作 A/B 开关）**
- 相比“常驻 Python 守护进程”，直接把 ~567 行的 `broker.py` + ~60 行的 `control.py` 下沉为 AgentENV 进程内的 Rust 模块 `src/agentenv/broker.rs` 具备四重压倒性优势：
  1. **0 ms 解释器启动与序列化/轮询开销**（直接消除 `~102–114 ms` early / `~56–58 ms` late，且无额外 daemon 管理与 IPC 跳转）；
  2. **净减少服务 cgroup 内存占用**（减少 4 个并发 Python 进程，不会像常驻 Python daemon 那样引入额外驻留内存，反而有助于降低总 PFN 与 `cgroup memory.peak`）；
  3. **零新增第三方依赖**（`vendor/agentenv/Cargo.toml` 已内置 `tokio`、`serde`、`serde_json`、`anyhow`、`libc`、`nix`、`uuid`、`futures`，保持 `--locked` 离线构建）；
  4. **天然满足隔离与生命周期一致性**：每沙箱拥有独立 `BrokerState`，`idax-native` 仍作为每沙箱独立子进程经 `privileges::spawn_tokio_command_scoped(..., &[], || Ok(()))` 启动（`kill_on_drop(true)`），故障隔离语义完全等价。

---

## 1. 全局工程红线与“零退化”守则（全程严守）

1. **目录与接口零破坏**：
   - 全部改动保持在 `IDAX_sandbox/` 内（`src/agentenv/`、`src/storage/`、`scripts/`、`tests/`、`improvements/rust_broker/`），通过 `apply-agentenv.py` / `apply-storage.py` 同步到隔离 `vendor/` 并刷新 `patches/`；不改写 `idaxfs/` 与 `baselines/AgentENV/`，**不改变外部 `SandboxBackend` / `aenv` CLI / HTTP API**。
   - **保留 `scripts/broker.py` 原封不动**，通过环境变量 `IDAX_BROKER_IMPL=rust|python`（默认 `rust`）支持同二进制干净 A/B 对照与即时回退。
   - 保持 `idax_broker` 配置项向后兼容（`rust` 模式下无需强依赖 `python3`，`python` 模式下使用 `config.broker`）。
2. **绝不阻塞 Tokio 运行时（防并发退化）**：
   - Rust Broker 内的同步文件 I/O（`fsync`、`hard_link`、`flock`）、同步 Unix Socket `SCM_RIGHTS`（与 Firecracker `idax.sock`、`idax-native` `control.sock` 通信）以及同步 VSOCK 通信（`idax.vsock`），**严禁直接在 Tokio async worker 线程上阻塞调用**，必须封装在 `tokio::task::spawn_blocking` 中执行，确保 3 个并发子沙箱真正并行推进、绝不拖慢 Firecracker HTTP/Tokio 调度。
3. **严格防止 `server` 进程 FD 泄漏（`native_server_fds()` 红线）**：
   - 现有 `tests/lifecycle.py::native_server_fds()` 在沙箱销毁后扫描 `/proc/<server_pid>/fd`，要求指向 `/native-cache/`、`/idax/`、`/idax-restored/`、`/native/` 的新增 FD 差集严格为 **`0`**；
   - 因此 `src/agentenv/broker.rs` 中：
     - `bind()` 与 `prepare_restore()` 打开的只读来源文件必须在 `sendmsg(SCM_RIGHTS)` 完成后**立刻释放（RAII `File`/`OwnedFd`）**，绝不长期缓存在 `Broker` 结构体中；
     - `native_call()` 经 `recvmsg(SCM_RIGHTS)` 收到的全部 FD 必须在接收瞬间封装进 `Vec<OwnedFd>`（即使中途报错解析失败也由 RAII 自动关闭）；
     - 传给 `idax-native` `stdout`/`stderr` 的 `native.log` `File` 在 `spawn` 后立即关闭父进程副本；
     - `Runtime::stop()` 与 `Drop` 必须可靠中止诊断 `idax-broker.sock` 监听任务、关闭 VSOCK 连接、优雅 `shutdown` 并 `wait` `idax-native` 子进程（若强制 kill 且 `(st_dev, st_ino)` 匹配才调用 `native-remove`）。
4. **100% 保留既有协议、诊断入口与全部开关语义**：
   - 外部测试（`tests/p2.py`、`tests/p3.py`、`tests/lifecycle.py`、`tests/p3_compact.py`）会直连 `work/idax-broker.sock` 发送 `probe-mmap` 和 `verify-reuse`。Rust Broker **必须继续在 `work/idax-broker.sock` 暴露轻量 Unix Socket 监听任务**（仅需极低开销的 `tokio::net::UnixListener`，服务与原 `dispatch` 一致的 JSON 行协议，并在 `stop()`/`Drop` 时取消并清理），保证所有既有 P2/P3/C1–C3 测试脚本**零修改直接通过**！
   - 保留 `work/idax-fault`（`seal`/`root`/`ram` 故障注入）、`work/idax-capture-probe`（32 MiB 报告后匿名页复用探针）、`terminal` 终止状态与 `invalidate` 调用、`EXDEV` 严禁 copy fallback、`O_DIRECT`、durable `FLUSH`、`NativeBlockGC` 事务排他与 `refresh_native`。
   - 完整继承全部已有环境变量开关，默认值与语义与 `fork_compact` 完全一致：
     `IDAX_GUEST_REPLY_BATCH=on`、`IDAX_HANDOFF_BATCH=on`、`IDAX_BUNDLE_BATCH_SYNC=on`、`IDAX_BROKER_READY_POLL=on`、`IDAX_PRE_FREEZE_SYNC=off`、`IDAX_NATIVE_QUEUES=1`、`IDAX_VSOCK_RECONNECT=fast`、`IDAX_RESTORE_PREFAULT_BYTES=131072`、`IDAX_CAPTURE_HANDOFF=on`、`IDAX_RETIRED_BINDINGS=on`、`IDAX_BINDING_DRAIN=on`、`IDAX_NATIVE_GC=on`、`IDAX_COMPACT_*`、`IDAX_FORK_TIMELINE`。
   - **保持 `IDAX_FORK_TIMELINE` 事件名完全一致**：继续输出 `broker_process_start`、`broker_clone_bundle`、`broker_native_init`、`broker_native_ready`、`child_bind_sources`、`child_restore_windows`、`broker_vsock_connect`，使既有分析脚本可直接对比。
5. **严禁性能退化的硬门槛**：
   - 除大幅降低 `early/late fork` 与 `start` 延迟外，必须验证：
     - **内存零退化（期望净改善）**：总 Host PFN、文件缓存 PFN、`cgroup memory.peak`、内存时间积分（`GiB·s`）相对 `python` broker 不得退化；
     - **其他操作零退化**：`snapshot` 时延、工具 CPU / 墙钟、F2 12 代收敛曲线与 `NativeBlockGC` 步进耗时、F3 选择性共享特性均不得退化；
     - **公平条件与仓库门禁**：沿用 `2 GHz` 锁频、`KSM=off`、`pool=off`、`DAMON=off`、串行反序多轮对照；原始 `runs/` 留在 `.gitignore` 忽略目录，入库单文件严格 `< 1 MiB` 且通过 `check_git_contents.py --index`。

---

## Phase 1：实现进程内 Rust Broker（消除 ~100–114 ms Python 冷启）

### 1.1 新增 `IDAX_sandbox/src/agentenv/broker.rs` 与 `idax.rs` 集成
1. **模块接线**：
   - 新增 `IDAX_sandbox/src/agentenv/broker.rs`，在 `scripts/apply-agentenv.py` 中将其复制到 `vendor/agentenv/src/sandbox/firecracker/broker.rs` 并在 `mod.rs` 注册 `mod broker;`；同时刷新 `patches/agentenv.patch`（确保 `apply-agentenv.py` 二次运行字节级幂等）。
   - 注意 `vendor/agentenv/Cargo.toml` 中 `uuid` 启用的 feature 为 `["serde", "v7"]`（无 `v4`），事务 ID 与临时目录名统一使用 `uuid::Uuid::now_v7().to_string()`。
2. **精确移植 `control.py` + `broker.py` 核心逻辑**：
   - **Unix Socket + `SCM_RIGHTS` 工具层**：
     - `vmm_command(path, request, fd: Option<RawFd>) -> Result<Value>`：30 s 超时，支持携带 0 或 1 个 `SCM_RIGHTS` FD，按行读回（上限 `8 MiB`），检错 `error` 字段；
     - `native_call(path, op, args) -> Result<(Value, Vec<OwnedFd>)>`：120 s 超时，`recvmsg` 接收最多 253 个 FD（`MSG_CMSG_CLOEXEC`），严格检查 `MSG_CTRUNC` 与 `8 MiB` 响应上限，任何错误路径自动释放已收 FD；
     - `GuestClient`：直连 `work/idax.vsock`，发送 `CONNECT 10555\n`，校验 `OK ` 前缀，支持 `connect_timeout` 与读写 timeout，按 `IDAX_GUEST_REPLY_BATCH` 注入 `reply_batch: bool`，完整复刻 `connect_inner` 的 `fast`（`20→250 ms` timeout，`2→20 ms` backoff，30 s 总截止）与 `legacy` 重连策略，以及 `thaw()` 中仅对只读 `status` 在 save-time transport reset 时重连、绝不盲重试 `restore-transaction`/`thaw` 或自动解冻。
   - **文件与事务原子性原语**：
     - `atomic_json(path, value)` 与 `publish_json(entries)`（遵守 `IDAX_BUNDLE_BATCH_SYNC=on|off`，4 vs 6 次 `fsync`，`finally` 清理残留 `.pending`）；
     - `clone_bundle(metadata, destination)`：逐条校验 `(st_dev, st_ino, st_size)`，同盘 `std::fs::hard_link`（跨盘 `EXDEV` 直接报错，严禁 copy fallback），重写 `root.json`/`image.json`/`idax.json`；
     - `cached_base(config)`：持有 `cache/cache.lock` 排他 `flock`，按有序本地 `(path, st_dev, st_ino, st_size, st_mtime_ns)` + `size` 命中 `catalog.json`，未命中则执行 `idax-native materialize` 并原子更新 `catalog.json`。
   - **完整 `Broker` 状态机**：
     - 启动路径（`Broker::start`）：
       - 保留 `broker_process_start` span 包裹整个初始化阶段（便于与 Python 版本同口径对比）；
       - `restore` 走 `broker_clone_bundle` + `clone_bundle`，冷启动走 `cached_base`；
       - 运行 `broker_native_init`（`native-init-hybrid`）并经 `spawn_tokio_command_scoped(..., &[], || Ok(()))` 拉起 `idax-native native-serve <native_dir> <queues>`，等待 `ublk.json` 就绪并记录 `broker_native_ready`；
       - 在后台启动轻量 Tokio 任务监听 `work/idax-broker.sock`（仅转发给同一 `Arc<Mutex<Broker>>` 经 `spawn_blocking` 执行，供 `probe-mmap` / `verify-reuse` 使用；正常 `Runtime::call()` **直接走进程内函数调用，不走 `idax-broker.sock` 往返**！）。
     - 捕获路径（`capture(destination)`）：
       - 完整保留 `IDAX_FORK_TIMELINE` 指标字段（`freeze_ns`、`seal_root_ns`、`handoff_ns`、`ranges_vsock_ns`、`prepare_source_rpc_ns`、`guest_handoff_ns`、`drain_*`、`report_free_ns`、`bundle_publish_ns`、`bundle_fsync_count`、`freeze_native_*` 等）；
       - 保留 `IDAX_HANDOFF_BATCH=on` 下**至多 1 个在途后台线程**（`std::thread::spawn`）与 guest `handoff` 并行调用 `prepare-source-batch`，确保在 `finally` 恢复 `eager=true` 前必先 `join` 并传播任何错误；
       - 保留 `retire_bindings()`、`IDAX_BINDING_DRAIN`（最多 3 轮 `drain-retired`，绝不强拆 `refs > 0` 的 pin 绑定）、`idax-fault` 注入、`idax-capture-probe` 复用探针、post-freeze 异常设 `terminal=true` 并调用 `invalidate`。
     - 恢复与解冻路径（`prepare_restore`、`thaw`、`fresh`、`metrics`、`probe_mmap`、`verify_reuse`、`stop`）：与 `broker.py` 逐项行为等价。
3. **`src/agentenv/idax.rs` 双后端切换**：
   - 将 `Runtime` 内部实现抽象为枚举 `Backend::Rust(broker::RustRuntime)` 与 `Backend::Python(PythonRuntime)`；
   - 由环境变量 `IDAX_BROKER_IMPL` 控制（默认 `"rust"`，允许 `"python"`，其他值报错）；
   - `Runtime::call()` 对 `Backend::Rust` 直接调用 `rust_runtime.call(request).await`（无额外 JSON-over-UDS 序列化/socket connect），仍完整执行 `self.gc.hold()`、`120 s` 超时保护、`live_bindings` 更新与 `refresh_native(&self.work)`！
   - 若 `fork_timing.rs` 需要支持附加 JSON 字段（如 `native_ready_ns`、`sources`、`attempts`），扩展 `fork_timing::Span` 提供 `set_extra(...)` / `insert(...)`，保持现有 `span(work, event)` 调用零改动。

### 1.2 Phase 1 单元与本地测试（启动 VM 前必须全过）
在 `IDAX_sandbox/Cargo.toml` 或 AgentENV 单元测中新增针对 `broker.rs` 的纯本地 Rust 单元测试（类似 `native_gc_tests` 方式引入或独立 `#[cfg(test)]`），至少覆盖：
1. `SCM_RIGHTS` 双向传递与 FD 零泄漏校验（验证发送/接收后调用方进程 `/proc/self/fd` 无残留，及 `MSG_CTRUNC`/错误响应下自动关闭 FD）；
2. `publish_json` 的 `IDAX_BUNDLE_BATCH_SYNC=on|off` 原子发布与失败路径 `.pending` 清理；
3. `handoff_batch` 后台线程失败传播与“先 join 再恢复 `eager=true`”时序不变量；
4. `retire_bindings` 的槽位代次单调递增、aperture 空洞复用与 `refs > 0` 保守保留；
5. `GuestClient` 在 save-time transport reset 下只重试只读 `status`、不对 `restore-transaction`/`thaw` 盲重试，且 post-freeze 错误置 `terminal=true` 并调用 `invalidate`。

---

## Phase 2：消除 `idax-native` 二次进程启动与 `ublk.json` 轮询（实证 A/B 决定默认值）

完成 Phase 1 后，先通过实测确认 `child_storage_broker` 的剩余构成（预期已从 `136–151 ms` 降至 `~33–37 ms`：`clone_bundle ~5 ms` + `native-init-hybrid ~8 ms` + `native-serve ~20–24 ms`）。随后实施并实证评估以下低风险加速（附独立开关 `IDAX_NATIVE_COMBINED_START=on|off`）：

1. **单进程合并启动（`idax-native native-serve-hybrid`）**：
   - 在 [`IDAX_sandbox/src/storage/main.rs`](../../src/storage/main.rs) 新增子命令（保留旧 `native-init-hybrid` 与 `native-serve` 完全不动）：
     ```text
     idax-native native-serve-hybrid <DIR> <SIZE_BYTES> --block-root <ROOT_JSON> [QUEUES] [--ready-fd <FD>]
     ```
   - 在同一个进程内顺序完成：① `native-init-hybrid` 目录/upper/radix 根初始化并直接写入 `ioEngine: 2`（`O_DIRECT`，避免重复读写 `global.json`）；② 立即进入 `native-serve` 创建 `ublk` 设备并监听 `control.sock`；
   - **预期收益**：省去一次完整 Rust 二进制 `exec` 与运行库初始化（`~7–9 ms`）。
2. **就绪管道通知（`--ready-fd <FD>`，替代 `ublk.json` 轮询）**：
   - `broker.rs` 创建匿名 `pipe`（读端 `CLOEXEC`，写端传给子进程 `--ready-fd`），`idax-native` 在写出 `ublk.json` 并就绪 `control.sock` 后立刻向 `--ready-fd` 写入就绪 JSON 并关闭写端；
   - `broker.rs` 直接阻塞/异步等待读端 EOF 即可瞬间感知就绪，彻底消除 `1–8 ms` 退避轮询延迟与竞争抖动（同时仍保留 `ublk.json` 磁盘文件供诊断与崩溃清理兼容）。
3. **A/B 实证门禁**：
   - 仅在 Phase 2 相对 Phase 1（`IDAX_NATIVE_COMBINED_START=off` vs `on`）在受控基准上呈现净正收益、且 P3/C1–C3 与 `O_DIRECT`/清理检查全通过时，默认置 `IDAX_NATIVE_COMBINED_START=on`；否则默认 `off` 并如实报告数据。

---

## Phase 3：全套正确性、隔离与零泄漏回归（必须 100% PASS）

全部测试在 `IDAX_BROKER_IMPL=rust`（新默认）下运行，并在最终报告给出完整命令与通过记录：

1. **构建与补丁幂等性**：
   - 连续两次执行 `apply-storage.py` 与 `apply-agentenv.py`，验证所有生成补丁与 `vendor/` 文件字节级幂等；
   - 完整编译 `idax-native` 与 AgentENV `server`（`--release --locked`）。
2. **本地单元测试**：
   - `cargo test --release --locked --manifest-path IDAX_sandbox/Cargo.toml`（现有 23 项 + 新增 `broker.rs` 与 `native-serve-hybrid` 单测）；
   - `python3 IDAX_sandbox/tests/fork_compact.py`（6 项）；
   - `python3 IDAX_sandbox/tests/source_identity.py`（同盘 hardlink + 跨盘 `EXDEV` 拒绝）。
3. **真实嵌套 L1 VM 正确性套件**：
   - `P2`（标准 `aenv` CLI、`libcrypto.so.3` 1,218 页逐页共享、零进程/设备/FD 残留）；
   - `P3`（四子 8,192 页共享与写隔离、`snapshot` 删父独立恢复、`pause→stop→build_from_paused_state`、报告后 32 MiB 复用竞态命中、`seal`/`root`/`ram` 三故障边界全通过）；
   - `p3_compact.py`（C1 Compaction 后跨子共享与私有 COW 保留、C2 节点压缩正文零复制、C3 `vmsplice` 真实 GUP pin 先保守保留、释放 pin 后再安全回收）。
4. **重点专项核查**：
   - 核验 `native_server_fds()` 在 P2/P3/C1–C3/B1/B3 全程结束后差集为 **`0`**；
   - 核验 `O_DIRECT` 标志在全部观测点为 `true`；
   - 核验服务 `cgroup` 中不再出现任何 `python3 ... broker.py` 进程，且沙箱销毁后 `idax-native`/`firecracker`/`ublkb*` 残留均为 **`0`**。

---

## Phase 4：受控性能评估与全维“零退化”矩阵（B1–B3）

所有实验均在 `IDAX_sandbox/improvements/rust_broker/experiment/` 独立开展（绝不覆盖 `results/paper-eval/`、`M1.5_fork/` 或 `fork_compact/`），严格串行执行，锁定 Socket 0 16 核 `2.0 GHz`、`KSM=off`、`pool=off`、`DAMON=off`、`IDAX_REPLAY_DRAIN_HEAD=1`，每组前清页缓存、串行反序执行。

### 实验矩阵

| 编号 | 对照配置 | 工作负载与轮次 | 核心评估目标与守底线断言 |
| :--- | :--- | :--- | :--- |
| **B1（三仓库完整 F1 + 独立 `late`）** | `overlaybd` vs `python_broker`（`IDAX_BROKER_IMPL=python`）vs `rust_broker`（默认 `rust`） | Xarray #6992、Sphinx #7590、Prettier #6604（7 分支 4 并发）+ Xarray 独立 `late`（无前置 snapshot），每配置 **2 轮反序**（共 24 次完整回放） | 1. 量化 `child_storage_broker`、`early fork`、`late fork`、`start`、`snapshot` 改善幅度；<br/>2. **零退化核验**：总 PFN、文件缓存 PFN、`cgroup peak`、内存积分（`GiB·s`）、Tool CPU/wall 相对 `python_broker` 不得退化（重点观察取消 4 个 Python 进程后的 PFN / `cgroup peak` 改善，并单独检查 Sphinx PFN 信号）。 |
| **B2（Phase 1 vs Phase 2 细粒度拆解）** | `rust_broker`（`IDAX_NATIVE_COMBINED_START=off`）vs `rust_broker + combined_start`（`on`） | Xarray #6992 前缀 + `early fork` + `start`（2 轮反序） | 精确拆解 `broker_process_start`、`broker_clone_bundle`、`broker_native_init`、`broker_native_ready`、`child_start_resume`、`child_envd_ready`，据此决定 `IDAX_NATIVE_COMBINED_START` 默认值。 |
| **B3（多代活链与 GC/Compaction 零退化）** | `rust_broker` 跑 `f2.py`（`Native GC + Selective Compact`，12 代 × 2 轮）与 `f3.py`（Selective vs Full-Suffix，1 轮确认或 2 轮） | 复用 `fork_compact` F2/F3 负载 | 证明 `rust_broker` 下 12 代活链 native 磁盘/正文 PFN 同样收敛、`NativeBlockGC` 零错误、`pinned_retired_bindings = 0`、4096/4096 热页 100% 共享、每代 fork 时延同步下降且无 FD 泄漏。 |

### 量化验收目标（以客观实测为准，未达标如实记录）
1. **核心时延目标**：
   - `child_storage_broker_max` 相对 `python_broker` 降低 **`≥ 95 ms`**（`early fork` 从 `136–151 ms` 降至 **`≤ 40 ms`**，若 Phase 2 奏效进一步降至 **`≤ 25 ms`**）；
   - **Xarray `early fork`** 相对 `python_broker`（`~860 ms`）显著下降，力争**追平或反超 OverlayBD（`~781 ms`）**；
   - **Sphinx & Prettier `late fork`** 力争**全面反超 OverlayBD**，同时大幅缩窄两者的 `early fork` 差距；
   - **冷启动 `start`** 与**独立 `late fork`** 同步提速。
2. **零退化守底线**：
   - 相对 `python_broker`：三仓库总 PFN 与 `cgroup peak` 持平或进一步下降（消除 4 个 Python 进程内存）；文件缓存 PFN 持平（差值在测量噪声内）；`snapshot` 时延持平或更快；Tool CPU 持平；
   - 所有分支补丁逐字节相等、退出码向量与 pytest/Jest 计数一致、`O_DIRECT = true`、零残留。

---

## 2. 交付清单（全部位于 `IDAX_sandbox/improvements/rust_broker/experiment/`）

1. `experiment/report.md`：完整中文技术与实验报告，包含：
   - 总体状态与逐项达成/未达标结论（绝不隐瞒异常样本）；
   - `rust_broker` 架构设计、FD 生命周期与 Tokio 非阻塞实现要点；
   - Phase 2（`native-serve-hybrid` + `--ready-fd`）A/B 实测表与默认值依据；
   - B1 三仓库 + 独立 `late` 完整对比表（含中位数、逐轮表与阶段拆解：`capture` / `child_storage_broker` / `child_start_resume` / `child_envd_ready`）；
   - 内存与 CPU 零退化核验表（PFN、文件缓存、`cgroup peak`、`GiB·s`、Tool CPU，附 `python` 进程移除前后的内存变化分析）；
   - B3 多代活链收敛与 P2/P3/C1–C3 正确性验收摘要。
2. 精简数据与图表（单文件严格 `< 1 MiB`，原始 `runs/` 留在 `.gitignore` 忽略目录）：
   - `README.md`（一键复现命令与新增开关表）；
   - `b1-medians.csv`、`b1-runs.csv`、`b1-captures.csv`、`b2-ablation.csv`、`b3-generations.csv`；
   - `b1-fork.svg`（三仓库 `early/late` 与 `child_storage_broker` 拆解对比图）、`b1-memory.svg`（PFN / `cgroup peak` 零退化核验图）；
   - `validation-final.json`、`checks-final.json`（含 `check_git_contents.py --index`、`apply-*.py` 幂等性与 `native_server_fds() == 0` 证明）。
