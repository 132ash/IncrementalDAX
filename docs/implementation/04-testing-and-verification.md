# 04. 测试与验证体系（Testing & Verification）

> **一句话理解本章**：跨越内核页缓存、虚拟化 EPT、增量 RAM 导出与持久化块存储的系统，任何微小竞态都会演变为静默数据损坏或资源泄漏。本章完整列出 `idaxfs/` 与 `IDAX_sandbox/` 的**四级验证金字塔（本地单测 → 专项正确性/竞态/故障注入 → 内核检测器 KASAN/KCSAN → 端到端里程碑铁证 P0–P4）**及每一项的精确运行命令。

---

## 1. 独立文件系统 `idaxfs/` 测试矩阵

以下命令均在 `idaxfs/` 目录下执行（请使用 `/usr/bin/python3` 以确保支持 `os.memfd_create`）：

### 1.1 快速本地单元测试（无需启动 VM）
```bash
cd idaxfs && source env.sh

# 1. 校验补丁与源码同步状态
/usr/bin/python3 linux/idax/prepare.py

# 2. 性能脚本与控制器逻辑单测（141 项，含 Round 3 窗口策略 try/finally 恢复测试）
/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v

# 3. 通用控制器、索引与协议单测（68 项）
/usr/bin/python3 -m unittest discover -s tests/unit -v

# 4. Host KVM 保留提示红黑树 C 测试（ASAN + UBSAN）
/usr/bin/python3 performance/scripts/lightweight_hints_test.py

# 5. Rust Native 存储服务单测（29 项，覆盖原位封层、CoW 索引、FLUSH 屏障与 10 个提交中断边界）
cargo test --features ublk --bin idax-overlaybd
```

### 1.2 真实 VM 集成测试与四阶段 KASAN / KCSAN 验证
通过 `demand_fanout_lab.py` 在真实 L1+L2 嵌套虚拟机中验证共享、写入隔离、分支交接与故障恢复：

```bash
# 基础冒烟与分支流程验证
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/basic --systems native --rounds 1 \
  --stage smoke branch

# KASAN + lockdep 调试内核四阶段完整验证（检测越界、UAF、锁顺序问题）
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/kasan --systems native --rounds 1 \
  --profile kasan \
  --stage smoke startup-lifecycle branch checkpoint-faults
```
*(若需排查并发数据竞争，先编译 `bash linux/env/build-kernel.sh kcsan`，再传入 `--profile kcsan`。)*

### 1.3 底层机制微基准（K1 / K2 / K3）与深度诊断
| 入口脚本 / 标识 | 验证核心机制 | 核心断言与关注指标 |
| :--- | :--- | :--- |
| `performance/scripts/lightweight_k1.py` | 当前集合游标 vs 历史全盘扫描（1k/100、10k/100、10k/1k） | 查询耗时、checkpoint `pause_ns`、Round 3 策略切换开销（`0.35–0.79 ms`） |
| `performance/scripts/lightweight_k2.py`（`c1/s1/c7/s7`） | 1 GiB 紧凑 `mmap` 窗口 + `< 512 KiB` 短期 `read` 窗口 | `read` 长期描述 `= 0`、`mmap` 描述 `= 0.500 MiB/VM`、退出后注册页 `= 0` |
| `performance/scripts/lightweight_k3.py` | 32 MiB 增量共享 + 32 代 `64 KiB` 覆写 + `BlockGC` | 每代写入 9 节点、0 正文复制、旧版本重放与来源 PFN 一致、GC 积压 `= 0` |
| 独立诊断标志 | `--cpu-profile` / `--cpu-counters` / `--checkpoint-diagnostic` / `prefault_profile=true` | Guest `cpu-clock`、Host `cycles:H` 锁调用栈、逐请求窗口/EPT 页计数 |

---

## 2. AgentENV / Firecracker 移植版 `IDAX_sandbox/` 测试矩阵

统一评测先按[构建指南](03-build-and-environment.md)校验两套构建清单，再运行[离线测试与 A/C 固定夹具](../../evaluation/rollout/README.md)。下列 M1 里程碑使用独立的历史实验编号和输入。

### 2.1 M1 的 P0–P4 验收测试（从仓库根目录执行）
`IDAX_sandbox/scripts/lab.py` 会自动创建隔离的嵌套 L1 宿主机（P0–P3 用 `8 GiB / 8 vCPU`，P4 用 `24 GiB / 16 vCPU` + `64 GiB` scratch），运行对应测试套件，结束后自动销毁外层 VM 与临时盘，并将结果与摘要保存至 `results/p*-lab.json`：

```bash
# P0：Linux 6.19.9 在 Firecracker 启动 + tools/pivot_root + OverlayBD 闭环（pool/DAMON=off）
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p0

# P1：双 Firecracker VM 非零 1 MiB (256 页) mmap 完整链路共享 + 写隔离（单 memslot，source-hints=true）
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p1

# P2：标准 aenv CLI (start/exec/upload/download/delete) + 基础库 libcrypto.so.3 (1218 页) 共享 + 零残留
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p2

# P3：完整正确性铁证集合（四路直接 fork 32 MiB 8192 页共享 / snapshot→删父→独立恢复 /
#     pause→stop→build_from_paused_state / 报告后 32 MiB 匿名页复用竞态 / seal·root·ram 三故障边界）
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3

# 同盘 hardlink 保持 inode、删父可读、跨盘 EXDEV 严格失败零复制验证
python3 IDAX_sandbox/tests/source_identity.py

# P3 扩展（fork_compact C1/C2/C3）：Compaction 后跨子共享与 COW 隔离、
# 节点压缩正文零复制，以及 vmsplice 真实 GUP pin 保守保留与释放后回收验证
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/compact-new-run \
  --test-script tests/p3_compact.py

# P4：受控 Xarray #6992 两轮交替真实对照（锁定 2 GHz / KSM=off / 自动恢复宿主配置）
sudo -n python3 IDAX_sandbox/scripts/benchmark.py
```

### 2.2 定向单元测试（RAM-ZERO 导出与 VSOCK 重连）
修改 Firecracker 内存导出或 broker 重连逻辑后，必须运行以下轻量定向测试：

```bash
# 1. Firecracker 显式 ZERO 与非连续 GPA→image_offset 定向单测
source IDAX_sandbox/scripts/env.sh
export CARGO_TARGET_DIR="$IDAX_SANDBOX_ROOT/build/integrated/firecracker-target"
export CFLAGS_x86_64_unknown_linux_musl="-I$IDAX_SANDBOX_ROOT/build/integrated/musl-include"

# 验证：报告丢弃后未经软件 dirty 标记的真实写入绝不会被误导为 ZERO
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_discarded_zero_and_untracked_reuse -- --exact

# 验证：非连续 GPA 区域到连续 RAM image_offset 的精确映射（排除 aperture）
cargo test --release --locked --target x86_64-unknown-linux-musl \
  --manifest-path IDAX_sandbox/vendor/firecracker/Cargo.toml -p vmm \
  vstate::memory::tests::test_dirty_memory_ranges -- --exact

# 2. M1.5 VSOCK 快速重连与事务校验单元测试（真实 Unix socket 模拟失效 status/超时/FD 释放）
python3 IDAX_sandbox/improvements/M1.5_fork/experiment/scripts/test_reconnect.py

# 3. 论文评估回放器 SIGPIPE 排空单元测试
python3 IDAX_sandbox/scripts/paper_eval/test_replay.py

# 4. 存储/Compaction/GC/Rust Broker 单元测试（37 项，含 300 代链、SCM_RIGHTS 零泄漏与 VSOCK 共享截止时间测试）
source IDAX_sandbox/scripts/env.sh
cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml compact_native_300_generations_and_bounded_gc

# 5. fork_compact 协议批写与批量交接重叠单元测试（6 项）
python3 IDAX_sandbox/tests/fork_compact.py

# 6. rust_broker P2/P3/C1–C3 审计（补充核验 live Python broker=0、全部正文 O_DIRECT=true 与 native_server_fds=0）
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p2 --test-script improvements/rust_broker/experiment/scripts/p2_audit.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/p2-new
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 --test-script improvements/rust_broker/experiment/scripts/p3_audit.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/p3-new
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --env IDAX_NATIVE_COMBINED_START=on --test-script improvements/rust_broker/experiment/scripts/compact_audit.py --output-dir IDAX_sandbox/improvements/rust_broker/experiment/results/compact-audit-new
```

### 2.3 故障注入与页复用竞态探针机制
`IDAX_sandbox` 内置了两类无侵入测试钩子（均由 `tests/p3.py` 自动驱动，也可在新测试中直接复用）：
1. **三边界故障注入**：向沙箱工作目录写入 `work/idax-fault` 文件，内容为 `seal`（封层前失败）、`root`（切根后失败）或 `ram`（设备/KVM 状态保存后 RAM 导出失败）。触发后必须验证：broker 进入 `terminal=true`、helper 不自动解冻、AgentENV 返回 `SandboxCaptureError::terminal` 并停止 VM、半成品快照目录被彻底清理。
2. **报告后页复用探针**：向 `work/idax-capture-probe` 写入 `{"bytes": 33554432}`。broker 会在 `report-free` 前预分配 `64 MiB`、释放后报告，在 `report-free` 与 `vCPU pause` 之间立刻重新分配并写入 `32 MiB` 确定性字节，恢复后经 `verify-reuse` 逐字节核验零丢失。
3. **退役绑定真实 GUP Pin 探针（C3）**：由于 Linux `6.19.9` 上 `mlock()` 对 `VM_MIXEDMAP` 区间不会设置 `VM_LOCKED` 标志，`tests/p3_compact.py` 通过 `guest-helper` 创建未读的 `vmsplice` pipe 对目标共享页施加真实 GUP 引用，验证 `native_drain.inc` 先保守保留该退役绑定、释放 pin 后再安全回收。

---

## 3. 通用验收红线清单

构建阶段的 SHA-256 校验用于确认输入与产物身份。实验仍须按测量目标核对共享链路、结果、I/O、资源清理和发布内容。
1. **完整共享链路铁证**：验证新文件页共享时，必须核对 `mmap` 的 **`文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN`** 四元组逐页一致，不以 `read()` 匿名副本或 RSS 充数；
2. **数据与执行一致性**：所有分支终态补丁（`git diff --binary`）逐字节相等，命令退出码向量与 pytest/Jest 计数一致；
3. **存储与回收核验。** 用根盘文件描述符的 `/proc/<pid>/fdinfo` 核对各层 `O_DIRECT`。A 的只读下层遵循 `a_direct_io`，可写上层始终缓冲，另核对 `a_damon` 与 guest 回读。C 需要正文直接 I/O 和持久 FLUSH 证据。分别记录 VMM 缓存和气球状态，A→C 仅报告系统整体差异。
4. **宿主资源零残留**：每组销毁后，新增的 Firecracker / `idax-native` / `broker` 进程、`/dev/ublkb*` 设备、native 来源 FD 差集均为 `0`，服务 `cgroup` 清空并删除，物理机 cpufreq 与 KSM 恢复原状；
5. **仓库合规检查**：提交前通过 `check_layout.py` 与 `check_git_contents.py --index`。

---

> **上一篇**：[03. 环境准备与完整构建指南](03-build-and-environment.md) · **下一篇**：[05. 实验复现与新实验接入指南](05-extending-experiments.md)
