# IDAX / Firecracker Milestone 1.5 执行计划：攻克 `fork` 恢复就绪时延

在 Milestone 1（`IDAX_sandbox/`）中，Firecracker + IDAX 已在 `Xarray #6992`（4 并发、7 分支）上实现了物理内存 PFN 并集 **−37.4%**、文件缓存 **−67.6%**、`snapshot` **−38.5%**、`save` **−52.3%** 与工具 CPU 持平（**+0.4%**），但暴露出一个集中的工程短板：
- `early fork`（三子就绪）：`2213.26 ms` vs OverlayBD `830.78 ms`（**2.66×**）
- `late fork`（三子就绪）：`2815.55 ms` vs OverlayBD `825.39 ms`（**3.41×**）

已确认慢的不是 capture（`late capture` IDAX 仅 `0.300 s`，比 OverlayBD `0.550 s` 还快），而是 **capture 之后的恢复就绪段**：IDAX 为 **`1.705 s`（early）/ `2.515 s`（late）**，基线仅 **`0.354 s` / `0.275 s`**。

本轮 M1.5 只聚焦这一件事：**先精确拆解 `1.705 / 2.515 s` 到底花在哪（特别是为什么 `late` 比 `early` 多出 `810 ms`），再对症砍掉主要工程瓶颈，把 `fork` 就绪时延压回接近甚至优于 OverlayBD，同时守住 M1 的全部内存与正确性成果。**

请 Codex **按 Phase 1 → Phase 2 → Phase 3 一次性连续执行**，最后输出一份完整反馈报告。

---

## 核心红线

1. **先拆清、再动手**：Phase 1 先在 `early fork` 与 `late fork` 上打出各子阶段毫秒时间线（含 3 个子沙箱的并发重叠情况），禁止盲改。
2. **严守 M1 已有收益与正确性**：
   - 不削弱 PFN 内存节省（`−37%`）、文件缓存节省（`−67%`）、`snapshot`/`save` 速度与工具 CPU 持平；
   - 不破坏 P3 已验证的显式 `zeroed` 零覆盖、报告后页面复用安全、VSOCK 重连后确认事务再解冻、同盘 hardlink / 跨盘 `EXDEV` 约束与 3 个故障边界；
   - 保持 `pool=off`、`DAMON=off`、`GC=off`、同 `6.19.9` 内核与 `O_DIRECT` + durable FLUSH 的公平对照条件，**不靠开启热池来掩盖恢复路径本身的慢**。
3. **验证保持直接轻量**：禁止 SHA256/产物哈希门禁与死板百分比卡点；正式对照仍采用 2 轮交替顺序，并同时展示 R1/R2 原始样本与中位数。

---

## Phase 1：精确拆解 `fork` 捕获后的 `1.705 / 2.515 s`（只计时、不改逻辑）

在 `IDAX_sandbox/` 的 `early fork` 和 `late fork` 路径中打轻量单调时钟（`CLOCK_MONOTONIC`）时间戳，拆清以下 6 个子阶段，并同时记录 **3 个子沙箱的起止时间（核查是否存在隐性串行化）**：

| 子阶段 | 测量内容 | 重点排查问题 |
| :--- | :--- | :--- |
| `1. parent_resume_thaw_ms` | 父 VM `resume` → VSOCK 重连 helper → 确认事务/解冻 → 返回允许启动子沙箱 | 父 VM 重连 helper 是否存在较长轮询退避（sleep backoff）或阻塞等待？ |
| `2. child_storage_broker_ms` | 每子沙箱启动 `scripts/broker.py` + native ublk 进程 + 来源 hardlink 准备 | Python `broker.py` 冷启动耗时多少？3 个子沙箱是否串行创建或争抢同一把锁？ |
| `3. child_fc_launch_fd_ms` | 启动 Firecracker 进程 + 通过 `SCM_RIGHTS` 传递来源 FD + 登记 binding | 是否逐个来源串行发 `SCM_RIGHTS` / 多次 socket 往返？`late` 次数是否显著多于 `early`？ |
| `4. child_load_window_ms` | Firecracker `load_snapshot` + 恢复 IDAX 设备/窗口 + 任何同步 EPT 预填 | 恢复期是否对历史全部窗口执行了同步 EPT 预填（直接解释 `late` 比 `early` 多 `810 ms`）？ |
| `5. child_resume_vsock_thaw_ms` | 子 VM `resume` → VSOCK 重连 helper → 解冻 → 解除屏障 | 3 个子 VM 的 VSOCK 重连/解冻是否耗时过长或有固定重试间隔？ |
| `6. child_envd_ready_ms` | 解冻后到 `envd` 就绪并能响应命令的耗时 | 是否存在与 IDAX 无关或被前序步骤拖慢的就绪探测延迟？ |

同时对比记录基线 `OverlayBD` 在相同阶段（`parent_resume`、`child_storage`、`child_fc_load`、`child_resume_envd`）的耗时，一眼定位差距究竟落在哪 1–2 个环节。

---

## Phase 2：按实测 Top-1 / Top-2 瓶颈实施定向优化

根据 Phase 1 的实际时间线，只对占比最高（合计覆盖 `>= 70%` 差距）的 1–2 个根因动手，保留清晰开关便于对照：

- **若瓶颈在 `child_load_window_ms`（恢复期窗口/来源同步 EPT 预填随代数线性膨胀）**：
  - 恢复加载设备状态时，只建立窗口元数据和宿主只读 VMA 映射，**严格遵守有界 `restore ready` 预映射预算**（仅预填有限热点范围，绝不在 `load_snapshot` 中对全部历史窗口做同步整段 EPT 预填）；其余冷窗口按需触发。
- **若瓶颈在 `child_storage_broker_ms`（每沙箱拉起 Python `broker.py` 冷启动或 3 子串行启动）**：
  - 将 `fork` 期间的 3 个子沙箱存储/VMM 准备彻底并发化；
  - 将 `scripts/broker.py` 的高频热路径（或启动/FD 登记逻辑）改为**常驻单进程复用**或直接下沉到 Rust `src/agentenv/idax.rs`，消除每 fork 一次就冷启动 3 个 Python 解释器的开销。
- **若瓶颈在 `parent_resume_thaw_ms` 或 `child_resume_vsock_thaw_ms`（VSOCK 重连轮询退避过慢）**：
  - 将粗粒度固定 sleep 轮询改为短初始间隔的快速重试（如 `1–2 ms` 起步）或事件驱动连接，同时严格保留“重连后先校验事务/根再解冻”的安全契约。
- **若瓶颈在 `child_fc_launch_fd_ms`（逐来源串行 `SCM_RIGHTS` 或多余 `fsync`）**：
  - 使用单次 `sendmsg` 批量传递所有来源 FD（Linux 单次最多支持 `253` 个 FD），并消除 fork 子分支 hardlink 过程中的非必要逐文件同步。

---

## Phase 3：回归验证与完整反馈报告

### 1. 必跑回归（精简、守底线）
- **正确性复核**：重跑 P3 关键铁证（4 子 32 MiB 新增文件 8,192 页共享 PFN + 写隔离、`snapshot → 删父 → start snapshot`、`pause → stop → build_from_paused_state`、报告后页面复用、3 个故障边界与 `EXDEV` 跨盘拒绝）。
- **端到端性能对照（与 M1 严格同条件）**：
  - `Xarray #6992`（4 并发、7 分支、104 条命令），`2 GHz`、KSM=off、pool=off、DAMON=off、GC=off、同一 `6.19.9` 内核、正文 `O_DIRECT` + durable FLUSH；
  - 串行、交替顺序（R1 OverlayBD→IDAX，R2 IDAX→OverlayBD），同时输出两轮原始样本与中位数；
  - 确认 7 分支最终补丁逐字节一致、104 条退出码与 22 个 pytest 计数一致、销毁后进程/ublk/FD/cgroup 零残留；
  - 检查 `check_git_contents.py --all-history` 与新增交付文件 `< 1 MiB`。

### 2. M1.5 反馈报告模板（Codex 完成后一次性输出）

```markdown
# IDAX / Firecracker Milestone 1.5（`fork` 时延优化）反馈报告

## 1. Phase 1 `fork` 后半段拆解结论（优化前实测，单位 ms）
| 子阶段 | IDAX early fork | IDAX late fork | OverlayBD early / late | 是否串行 |
| :--- | :---: | :---: | :---: | :---: |
| `capture`（对照组参考） | | | | — |
| `1. parent_resume_thaw_ms` | | | | |
| `2. child_storage_broker_ms` | | | | |
| `3. child_fc_launch_fd_ms` | | | | |
| `4. child_load_window_ms` | | | | |
| `5. child_resume_vsock_thaw_ms` | | | | |
| `6. child_envd_ready_ms` | | | | |
| **合计三子就绪（含 capture）** | | | | |

- **`late` 比 `early` 多出 ~810 ms 的精确原因**：[1-2 句话直接给出证据]

## 2. Phase 2 实施的优化与改动
- **改动摘要与文件列表**：[只列实际落地的 1-2 项对症优化与开关]
- **优化后的子阶段拆解对比**：[简表展示上述 6 个子阶段在优化前后的变化]

## 3. 端到端公平对照（Xarray #6992，两轮原始样本 + 中位数）
| 指标 | OverlayBD (R1 / R2 / 中位数) | IDAX M1 基线中位数 | IDAX M1.5 (R1 / R2 / 中位数) | M1.5 vs M1 | M1.5 vs OverlayBD |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 冷启动 `start` (ms) | | | | | |
| `snapshot` 总耗时 (ms) | | | | | |
| `snapshot save` (ms) | | | | | |
| `early fork` 三子就绪 (ms) | | | | | |
| `late fork` 三子就绪 (ms) | | | | | |
| 物理 PFN 并集最大值 (MiB) | | | | | |
| 文件缓存 PFN 并集最大值 (MiB) | | | | | |
| `cgroup memory.peak` (MiB) | | | | | |
| 工具累计墙钟 (s) | | | | | |
| 工具 CPU (s) | | | | | |

## 4. 正确性与清理复核
- P3 核心铁证（32 MiB 8,192 页共享 / 删父恢复 / pause 恢复 / 页面复用 / 3 故障边界 / EXDEV）：[PASS / FAIL]
- 7 分支最终补丁字节一致 + 104 条退出码与 pytest 一致 + 销毁零残留：[PASS / FAIL]
- Git 内容检查：[PASS / FAIL]

## 5. 收口结论
- [一句话说明 `fork` 瓶颈是否已解决，以及当前 Firecracker + IDAX 的整体竞争力]
```
