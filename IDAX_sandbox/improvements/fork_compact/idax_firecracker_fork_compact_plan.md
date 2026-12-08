# IDAX / Firecracker `fork_compact` 执行计划：Early Fork 加速、Native BlockGC 与 DAX 感知后缀 Compaction

本计划基于已完成并验证通过的 **M1.5 与论文评估（`IDAX_sandbox/`，commit `bb6ce1e5`）** 制定，目标是补齐面向 **USENIX FAST** 投递的最后两块核心系统短板：

1. **攻克 `early fork` 捕获路径高开销**：E1 中 IDAX 虽已将物理 PFN 降低 `15.6%–35.8%`、`snapshot` 加快 `8.2%–43.6%`，但三仓库 `early fork` 仍比 OverlayBD 慢 **`+43.4% 至 +65.3%`**（E1 实测 `save_ns` 已比基线快 `85–200 ms`，差距集中在 `prepare_ns`：`handoff_ns` 高达 `97–492 ms`、`freeze_ns` 高达 `71–169 ms`；E3 亦暴露单次 `531–777 ms` 交接尾延迟）。
2. **打通 Firecracker / AgentENV 侧存储回收与多代演进全闭环**：
   - **Native BlockGC（回收无引用层）**：把独立 `idaxfs` 的有界可达性回收思想完整接入 Firecracker / AgentENV 生命周期，消除 E3 中仅靠 image-cache GC 导致 `gc_collected=0` 的缺口；
   - **彻底解决“活链 GC 时被部分小描述阻碍整块回收”问题**（包括存储层 `source_sectors`/`node_counts` 中的少量元数据残余扇区钉死整块 `32 MiB` 来源文件，以及 VMM/Broker 侧历史 `bindings` 只增不减或残余小页面 `refs > 0` 钉死旧来源）；
   - **面向 DAX 共享语义的预算触发后缀 Compaction**：在保护只读基础前缀 `(st_dev, st_ino)` 不变的前提下，按**槽位预算**与**低存活率死块阈值**双条件触发后缀选择性合并，真正实现多代活链磁盘与 PFN 空间收敛、突破单根 **256 槽位**硬上限，并量化剖析“合并回收碎片 vs 新旧分支瞬时 inode 分叉”的 DAX 专属 Tradeoff。

请 Codex **按 Phase 1 → Phase 2 → Phase 3 → Phase 4 连续执行**，每阶段满足硬核铁证后再推进，最后一次性输出完整反馈报告、CSV 摘要、图表与 PFN 证据。

---

## 0. 全局工程红线（全程严守）

1. **隔离与零破坏**：继续保持所有改动位于 `IDAX_sandbox/`（`src/`、`scripts/`、`tests/`、`improvements/fork_compact/`），通过 `apply-*.py` 同步到隔离 `vendor/` 并刷新 `patches/`；不覆写 `idaxfs/` 与 `baselines/AgentENV/`，**不改变外部 `SandboxBackend` / `aenv` CLI / HTTP API**。
2. **先观测、再优化、留开关**：
   - 每个优化点必须有明确的开关环境变量（默认开启新行为，可切回旧行为做干净 A/B 对照）；
   - 禁止盲目关闭正确性屏障换速度：**严禁破坏 `O_DIRECT` 正文 I/O、durable `FLUSH`、显式 `zeroed` RAM 导出、报告后页面复用安全、VSOCK 事务失效（禁自动解冻）、同盘 hardlink / 跨盘 `EXDEV` 拒绝及 3 个故障边界**。
3. **绝对守住 M1.5 / E1 已有收益**：
   - 保持 `pool=off`、`DAMON=off`、同 `6.19.9` 内核、`2 GHz` 锁频、`KSM=off` 的严格公平对照条件；
   - 不削弱 E1 已取得的内存节省（PFN / 文件缓存 / `cgroup peak`）、`snapshot` 速度与工具 CPU 持平表现。
4. **轻量直接验证**：沿用直接字节比较、完整 `文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN` 逐页核对、退出码/pytest 一致性、零残留与 `check_git_contents.py --all-history`（所有入库单文件 `< 1 MiB`）；不引入 SHA256 门禁，原始大日志留在被忽略的 `results/runs/`。
5. **独立目录保存结果**：所有本轮实验脚本、原始运行记录与汇总产物保存在 `IDAX_sandbox/improvements/fork_compact/experiment/`（不覆盖 `results/paper-eval/` 与 `improvements/M1.5_fork/` 的历史基线）。

---

## Phase 1：`early fork` 捕获路径精确拆解与定向加速

### 1.1 问题现场（E1 已知证据）
从 `IDAX_sandbox/results/paper-eval/e1/*/results/p4-lab.json` 已直接观测到：
- IDAX 的 `early fork` 内部 `save_ns` 已比 OverlayBD 快 `85–200 ms`（Xarray `220–259` vs `424 ms`），真正拖慢 `early fork` 的是 `prepare_ns`（Xarray `259–678 ms`、Prettier `197–451 ms`、Sphinx `191–314 ms`）：
  - **`handoff_ns`**：Xarray `97.3 / 327.0 / 492.0 ms`（`~11,800` 页），Prettier `110.1 / 218.6 / 339.2 ms`，Sphinx `74.6 / 81.5 / 200.2 ms`（对比独立 `idaxfs` Round 3 两次交接合计仅 **`26.4 ms`**！）；
  - **`freeze_ns`**：Xarray `136.9–169.1 ms`，Sphinx `98.8–101.7 ms`，Prettier `70.6–118.8 ms`；
  - **`seal_root_ns`**：仅 `7.3–8.8 ms`（已极快）。
- **代码已暴露的直接疑点**：
  1. [`scripts/broker.py`](../../scripts/broker.py) 第 265–279 行在 `handoff` 循环中，对 `ranges` 返回的**每一条 extent** 单独新建 Unix Socket 调用一次 `prepare-source`，同步等待 Firecracker `EventManager` 处理 `KVM_IDAX_SOURCE` ioctl 与 [`src/firecracker/idax.rs`](../../src/firecracker/idax.rs) 中的线性 `self.state.hints.retain(...)`（$O(N \times 4096)$），且与 guest `handoff` **完全串行**！
  2. [`src/guest-helper/src/main.rs`](../../src/guest-helper/src/main.rs) 的 `ranges` 每次仅返回 256 行 JSON，跨 VSOCK 多次往返且 Python 侧反复序列化/反序列化；
  3. `broker.py` 打包 `bundle` 时执行了 3 次 `atomic()`（共计 6 次串行 `fsync`）；
  4. `freeze_ns` 达 `100–170 ms`，需查清耗时分布（冷启动+前缀产生的脏页经单队列 `native-serve ... 1` 刷盘、ext4 journal `FLUSH`、抑或 `FIFREEZE` 自身停顿）；
  5. `child_storage_broker` 仍占约 `85–101 ms`（每子冷启 Python `broker.py` + `native-init-hybrid` + `native-serve`）。

### 1.2 Step 1.1：先补齐 `capture` 内部细粒度 `CLOCK_MONOTONIC` 拆解（只观测、不盲改）
扩展现有 `IDAX_FORK_TIMELINE`（`fork_timing.py` / `broker.py` / `idax.rs`），在 `Xarray #6992` 与 `Prettier #6604` 的 `early fork` 上打出以下子阶段真实毫秒数与调用次数：
1. `pre_freeze_connect_ms`（若首次连 VSOCK）与 `freeze_ioctl_ms`（同时记录冻结前 guest `/proc/meminfo` 的 `Dirty` + `Writeback` 页数及 `idax-native` 期间 `write_bytes`/`flush_ns`）；
2. `seal_root_ms`（`native checkpoint` vs `broker.root()` vs `guest root ioctl`）；
3. `handoff` 内部细分：
   - `ranges_vsock_ms` 与往返次数、总 rows / extents 数量；
   - `prepare_source_rpc_ms` 与调用次数、Firecracker 内 `ioctl_ms` 与 `hints_retain_ms`；
   - `guest_handoff_ioctl_ms`（`IDAX_NATIVE_CATALOG_HANDOFF`）与总交接页数；
4. `report_free_ms`（`checkpoint_flush` 写入耗时与报告页数）；
5. `bundle_publish_ms`（hardlink + 3×`atomic` `fsync` 耗时）；
6. `child_storage_broker_ms` 细分（Python 进程启动 vs `clone_bundle` vs `native-init-hybrid` vs `native-serve` 就绪）。

### 1.3 Step 1.2：按实测 Top 瓶颈实施定向优化（附独立开关）

依据 Step 1.1 数据，重点落地以下高确定性优化，每项保留环境变量开关支持独立 A/B：

1. **批量化 + 并行化来源准备与页交接（`IDAX_HANDOFF_BATCH=on|off`，默认 `on`）**：
   - 在 `src/firecracker/idax.rs` 新增控制操作 `prepare-source-batch`：单次 Unix socket 请求接收整批 `ranges`，在 Firecracker 侧先按 `(index, generation)` 排序并**合并相邻/重叠区间**（减少冗余 `KVM_IDAX_SOURCE` ioctl），再批量更新 `state.hints`（改用按 `(index, generation)` 索引或合并排序结构，彻底消除逐条 $O(4096)$ `Vec::retain` 扫描）；
   - 在 `scripts/broker.py` 中：
     - 将 `prepare-source-batch` 提交给后台工作线程，与 `guest.call('handoff', ...)` **真正并行执行**（与 `idaxfs` Round 2/3 对齐），仅在 `finally` 恢复 `eager=true` 前 `join` 等待全部来源准备完成并核查无错误；
     - 保持 `guest-helper` 协议有界安全的前提下，将单次 `ranges` 批量上限从 `256` 提升至 `1024`（并校验上限），大幅减少 VSOCK 往返与 JSON 编解码次数。
   - **目标**：消除 `broker.py` 逐 extent Socket 往返和偶发 `500–777 ms` 交接尾延迟，把 Firecracker 侧 `handoff_ns` 压低至接近 `idaxfs` Round 3 量级（几十毫秒级）。

2. **合并 `bundle` 原子落盘同步（`IDAX_BUNDLE_BATCH_SYNC=on|off`，默认 `on`）**：
   - 将 `broker.py` 捕获末尾 `root.json`、`image.json`、`idax.json` 三次串行 `atomic()` 合并为：一次性写出 3 个 `.pending` 文件 → 并行/连续 `fsync` → 原子 `rename` → **单次目录 `fsync`**（保持完全相同的崩溃原子性与持久语义）。

3. **针对 `freeze_ns`（100–170 ms）的实证优化（`IDAX_PRE_FREEZE_SYNC=on|off` / `IDAX_NATIVE_QUEUES=N`，按 Step 1.1 证据决策）**：
   - **若 Step 1.1 证明 `freeze_ns` 主要耗在单队列 `ublk` 刷写冷启动/上传残留脏页**：
     - 评估将 `broker.py` 启动 `native-serve` 的默认队列数从 `1` 提升至 `2`（与 2 vCPU 匹配，需验证 `FLUSH` 跨队列独占屏障与 P3 故障测试全通过）；
     - 评估在 `FIFREEZE` 冻结窗口前执行一次非冻结的 `syncfs`（对业务进程无阻塞，提前把可写脏页落盘，缩短 `FIFREEZE` 锁表停顿），并实测它对端到端 `early fork` 总耗时是否确实为净收益（若无净收益则不默认开启，如实记录数据）。
   - **重要口径核查**：同时实测“独立 `late fork`（前面**不**紧跟 `repository snapshot`）”与“E1 原顺序（前置 `repository snapshot` 后紧跟 `late fork`）”，彻底明确 `early` 与 `late` 的真实延迟特性。

4. **按需评估 `child_storage_broker_ms` 瘦身**：
   - 若 Step 1.1 显示 `child_storage_broker` 仍占 `fork` 后半段大头（`> 80 ms`），检查能否复用一个轻量常驻控制进程或精简子分支 `native-init-hybrid` 启动路径（消除非必要的重复子进程冷启与冗余目录同步），在保证每沙箱进程与故障隔离的前提下进一步压缩子分支存储就绪时间。

---

## Phase 2：Firecracker / AgentENV 侧 Native BlockGC 与退役绑定清理

### 2.1 根因定位：为什么 E3 活链中 `gc_collected = 0`？
当前 `IDAX_sandbox` 存在两层叠加的泄漏，导致历史只读层在活链期间完全无法回收：
1. **缺少 Native Reachability GC**：AgentENV 的 `image/cache/service.rs` 只回收 OCI image cache，根本不感知 `idax/root.json` 中的 `sources[]`、`nodes[]`、`upper-*.data`、`snapshot-*.json` 与受管 hardlink。
2. **Broker & VMM 侧“历史绑定粘滞”**：
   - [`scripts/broker.py`](../../scripts/broker.py) 中 `self.bindings` 只增不减，从未释放已退出当前 `root.sources`/`root.nodes` 的旧 binding；
   - `capture()` 把全部历史 `self.bindings` 统统 hardlink 进新快照目录；`clone_bundle()` 和 `publish_bundle()` 照单全收地继承给每个子沙箱，且 `NATIVE_LEASES` 持续打开这些死来源的 FD！

### 2.2 Step 2.1：设备侧“退役绑定自动释放（Retired Binding Unbind）”
在 `scripts/broker.py`、`src/firecracker/idax.rs` 与 `src/agentenv/idax.rs` 中建立精确的绑定退休机制：
1. **区分活跃槽位与历史绑定**：每次 `root` 更新与 `handoff` 完成后（以及子沙箱 `restore-ready` 之后），broker 调用 Firecracker `query` 读取全部 binding 的 `refs` 计数：
   - 计算当前 `root.json` 引用的物理文件身份集合 `active_inodes = {(dev, ino) for r in root.sources + root.nodes if r}`；
   - 对任意不在 `active_inodes` 中且 Firecracker 报告 **`refs == 0`** 的旧 binding，立刻调用 Firecracker `release(index, generation)`（清除 HVA `mmap`、释放只读 FD、清除关联 KVM hints），并从 `self.bindings` 中移除该记录。
2. **仅向快照/子分支传递最小必要绑定**：
   - `capture()` 与 `publish_bundle()` 只写入并 hardlink **`active_inodes` ∪ `still_referenced_bindings (refs > 0)`**，彻底斩断死来源沿子分支链条无限传染。
3. **追踪“阻碍释放的残余小引用”（为 Phase 3 提供诊断依据）**：
   - 若某个旧 binding 已不在 `active_inodes` 中，但 `refs > 0` 导致无法立即 `release`，在 broker metrics 与捕获记录中显式统计 `pinned_retired_bindings`（数量、槽位、剩余 `refs` 与关联文件字节数），用于定量观测并验证 Phase 3 的 Binding Drain 效果。

### 2.3 Step 2.2：实现并接入 `NativeBlockGC`（移植 `idaxfs/BlockGC` 思想到 AgentENV）
在 `IDAX_sandbox/src/agentenv/`（新增 `native_gc.rs` 或扩展 `src/agentenv/idax.rs`）中实现生产级、有界、崩溃安全的 **Native BlockGC**，由 `IDAX_NATIVE_GC=on|off` 控制（与旧 `IDAX_IMAGE_GC` 清晰解耦）：

1. **四类严格 GC Root（绝不误删任何存活引用）**：
   - **Root 1（活跃沙箱）**：当前所有存活沙箱（含正在创建/恢复/捕获中）的工作目录 `native/image.json`、`native/index-*.json`、`native/upper-*.{data,index}`、以及活跃 Firecracker 实例仍持有的 `bindings`；
   - **Root 2（已发布与托管快照）**：`managed-snapshots/` 与本机 POSIX repository 中所有未删除快照的 `idax/idax.json`、`idax/root.json` 及其中列出的全部 `sources`/`nodes`/`bindings`；
   - **Root 3（暂停状态与在途事务）**：`FirecrackerPausedState` 与正在执行的 `capture` 事务目录；
   - **Root 4（基础缓存与全局租约）**：`runtime/native-cache/` 中的基础镜像物化根目录及 `NATIVE_LEASES` 正在持有的 FD。
2. **按受管目录与 `(st_dev, st_ino)` 精确回收**：
   - 回收候选范围严格限定在受管沙箱/快照 native 产物目录内的不可变历史文件（旧 `upper-*.data` / `upper-*.index`、旧 `index-*.json` / `index-*.nodes`、旧 `snapshot-*.json`、已退役快照目录的 `source-*` hardlink）；**绝不触碰受管目录外的外部基础文件**；
   - **单轮有界步进**：每次 `collect(budget=64)`（可配置 `1..=4096`）最多扫描 64 个候选文件，避免大扫除阻塞正常业务；
   - **删除前二次安全核验（对齐 `idaxfs/linux/qemu/native_block_gc.py`）**：
     - 候选不在任何 GC Root 可达路径集合中（且按 `(st_dev, st_ino)` 核对未被活跃目录作为主唯一链接保留）；
     - 以 `O_RDONLY | O_CLOEXEC | O_NOFOLLOW` 打开候选文件 → 二次校验 `(st_dev, st_ino)` → 尝试非阻塞排他锁 `flock(LOCK_EX | LOCK_NB)`（若被其他读取方持锁则记为 `busy` 并延后，绝不强删）→ `unlink` → 对发生删除的父目录批量执行一次 `fsync`；
   - **触发时机与独立追踪**：
     - 在沙箱删除、快照删除、以及每次捕获/Compaction 完成后异步或按有界步进触发；同时支持配置后台维护间隔（如 `1 s`）；
     - 写入独立追踪日志 `IDAX_NATIVE_GC_TRACE=/path/native-gc.jsonl`，明确输出：`examined`、`removed_files`、`removed_bytes`、`reclaimed_unique_inodes`、`reclaimed_disk_blocks_bytes`、`busy_skipped`、`pending_candidates`、`pinned_by_live_root_count`、`pinned_by_binding_ref_count`、`elapsed_ns`。

---

## Phase 3：面向 DAX 共享语义的预算触发后缀 Compaction（破解“部分小描述钉死整块”与 256 槽位上限）

### 3.1 为什么只有 BlockGC 还不够？—— “小残余钉死整块”的双重机理
在 E3 这样的多代覆写活链中（每代覆写 `16 MiB` 热点 + 写 `16 MiB` 交替槽），即使接上了 Phase 2 的 `NativeBlockGC`，一个已经 99% 被覆盖淘汰的 `32 MiB` 老来源文件仍可能因两类“小描述”永远无法释放：
1. **存储层小块残余**：第 $g$ 代落盘时，`ext4` 顺手写入了几个 `4 KiB` 的目录块、inode table 块、journal 块或小配置文件。第 $g+2$ 代把 `32 MiB` 业务大文件全覆盖了，但 `root.source_sectors[slot]` 仍为 `16–128` 扇区（仅 `8–64 KiB`，存活率 `< 0.2%`！），或者旧 `.nodes` 文件中还剩 `1–2` 个未改子树节点（`root.node_counts[slot] > 0`）。于是整块 `32 MiB` 文件依然在当前 `Root` 可达集合里，BlockGC 根本无权删除！
2. **Guest/VMM 侧小映射残余（`refs > 0`）**：即便后端把那几十 KiB 活扇区搬迁到新紧凑来源、让旧槽位在 `Root` 中归零，运行中的父 VM 内核若仍有哪怕 1 个 `4 KiB` 共享页或紧凑窗口引用着旧 `(binding, generation)`，`b.refs > 0` 仍会阻止 Firecracker `release` 该旧 `32 MiB` 来源！

### 3.2 Step 3.1：核心存储原语 —— 选择性后缀 Compaction（`compact-suffix`）
在 `baselines/AgentENV/storage/overlaybd`（经 `IDAX_sandbox/patches/storage.patch` + `src/storage/`）的 `shared_index.rs` 与 `native_snapshot.rs` 中，实现 **DAX 感知的后缀 Compaction**：

1. **严格保护稳定前缀（Prefix Protection）**：
   - **`slot 0`（物化基础镜像）默认为不可合并前缀**（可扩展支持保护高扇出公共父快照前缀），**永不重写基础镜像**，确保同机全部沙箱对基础层的 100% `(st_dev, st_ino)` 共享永远不受影响；
   - 仅运行期产生的后缀来源（`slot >= 1`）与后缀 `.nodes` 文件属于可合并候选。
2. **基于 `Root` 精确元数据的双条件触发策略**（全部支持环境变量配置，便于消融）：
   对每个后缀正文槽位 $s$，直接用 `Root` 已有的 `source_sectors[s]` 与 `sources[s].bytes` 以 $O(1)$ 计算：
   $$\text{live\_bytes}(s) = \text{source\_sectors}[s] \times 512, \qquad \text{live\_ratio}(s) = \frac{\text{live\_bytes}(s)}{\text{sources}[s].\text{bytes}}, \qquad \text{dead\_bytes}(s) = \text{sources}[s].\text{bytes} - \text{live\_bytes}(s)$$
   满足以下任一条件即触发后缀 Compaction（`IDAX_COMPACT_MODE=auto|off|force`，默认 `auto`）：
   - **条件 A（槽位预算触发 — 突破 256 槽位硬上限）**：
     - 活跃正文来源数 `live_sources >= IDAX_COMPACT_MAX_SOURCES`（默认 `24`，参考 AgentENV `32 - prefix/4` 思想；远低于 256 硬上限，测试 256+ 代时可验证自动回落）；
     - 或活跃索引节点文件数 `live_node_files >= IDAX_COMPACT_MAX_NODES`（默认 `24`）。
   - **条件 B（低存活率“小残余碎片”触发 — 专治部分小描述钉死整块）**：
     - 存在存活率低于阈值 **`live_ratio(s) < IDAX_COMPACT_MIN_LIVENESS`**（默认 `0.30`，即死数据超 70%）的后缀来源，且这些低存活率后缀来源的可回收死空间之和 **`sum(dead_bytes) >= IDAX_COMPACT_MIN_RECLAIM_BYTES`**（默认 `32 MiB`）；
     - **关键 DAX 共享感知策略（选择性合并 vs 全后缀合并）**：
       - 仅选取**低存活率（被小残余钉死）的后缀来源**（或在触发条件 A 槽位预算时，按 `live_ratio` 从低到高选取一批最陈旧/最碎片化的后缀来源），**不去动存活率高（例如 `> 70%`）且正被近期兄弟分支热共享的来源文件**！
       - 这样既把 99% 已死的 `32 MiB` 老文件释放出来，又**最大限度保留热共享层的原 `(st_dev, st_ino)` 不被破坏**（支持参数 `IDAX_COMPACT_SELECTIVE=on|off` 对比“选择性合并”与“全后缀合并”的共享/碎片 Tradeoff）。
3. **零拷贝原位兼容的紧凑重写与原子发布**：
   - 遍历当前 `SharedIndex` radix 树，仅提取落入**被选中待合并槽位集合 $S$** 的**仍然可达的 live 4 KiB 对齐块**（跳过已被覆盖的死块与全零块），顺序紧致写入 **1 个新的只读 LSMT 来源文件**（`compact-<gen>-<uuid>.data`，权限 `0444`，含匹配的 LSMT header/trailer 与新 UUID generation）；
   - 重写指向 $S$ 的 radix 路径，将旧槽位在 `new_root.sources[s]` 中清零置 `None`（`source_sectors[s] = 0`）；若节点文件也达到碎片/数量预算，同步将当前可达节点紧致写入 1 个新 `.nodes` 文件并释放全部旧 `.nodes` 槽位；
   - 严格沿用现有 `pending → fsync → rename → dir fsync` 原子发布流程，确保任何故障点中断后可完全恢复，不破坏老版本根与老兄弟沙箱。
   - **安全校验**：Compaction 完成后新根必须通过 `SharedIndex::validate()`，所有被合并槽位的 `source_sectors == 0 && sources[s].is_none()`，且合并前后对整个虚拟盘的逻辑读结果逐字节完全一致。

### 3.3 Step 3.2：破解 Guest / VMM 侧“残余小映射钉死旧绑定”（Retired-Binding Drain）
后端把旧槽位从 `Root` 中清空后，必须确保**运行中的父 VM 与后续派生子 VM 不会继续因为几个 4 KiB 残余页的 `refs > 0` 而钉死旧 `32 MiB` 来源**：

1. **Guest 驱动侧：退役绑定范围失效 / 重绑定（Retired-Binding Eviction）**：
   - 检查 `idaxfs/linux/idax/`（及 `IDAX_sandbox/vendor/linux/drivers/block/idax/`）在 `IDAX_NATIVE_BLOCK_ROOT` 切换新根时的行为：
     - 当新提交的 `block-root` 中不再包含某个旧 `(binding, generation)` 时，检查父 VM 中是否还有缓存的 `struct native_binding` / 共享范围 / 紧凑 `mmap` 窗口仍引用该退役绑定；
     - 在已冻结挂载点下，通过新增或扩展 ioctl / 切根选项（`drain_retired`），将指向**已退役绑定**的极少数只读共享范围与紧凑窗口条目安全撤除（撤销只读 PTE + TLB flush + 释放 `native_binding` 引用，**绝不丢弃脏页，绝不破坏 `MAP_PRIVATE` 匿名副本**；若遇 DMA pin / `mlock` 则保守跳过并记入 `drain_skipped_pinned`）。下次访问这些极少数残余元数据页时，按需沿新紧凑 `Root` 自动映射到新紧凑来源！
2. **VMM & Broker 侧即时释放**：
   - `drain_retired` 完成后，被合并旧来源的 Firecracker `refs` 立刻归 `0` → broker 调用 `release(index, generation)` 解除 HVA 映射并关闭 FD → `NATIVE_LEASES` 释放旧引用 → **`NativeBlockGC` 立即 `unlink` 整块 `32 MiB` 旧文件并归还宿主机页缓存与磁盘块**！
3. **老兄弟分支的零中断共存（DAX Tradeoff 核心机制）**：
   - 若某老兄弟沙箱在 Compaction 之前就已经 fork 出去且仍在运行，它拥有自己独立的目录 hardlink 与 Firecracker FD，继续从旧来源无中断读取；新紧凑根使用新 inode，后续从新根派生的全部新子沙箱 100% 共享新紧凑来源 PFN；一旦老兄弟沙箱销毁，`NativeBlockGC` 在下一轮立即回收旧来源的最后一个硬链接，磁盘与宿主 PFN 彻底收敛！

---

## Phase 4：系统性验证、对比实验与 FAST 论文级评估

全部实验严格运行在受控嵌套 L1 KVM 宿主机（`2 GHz` 锁频、`KSM=off`、`pool=off`、`DAMON=off`、同 `6.19.9` 内核、正文 `O_DIRECT` + durable `FLUSH`）。

### 4.1 必跑正确性与边界铁证（全部 PASS 才可进入性能评估）
1. **Rust 存储层单元测试 + 300 代突破 256 槽位压测**：
   - 验证 `compact-suffix` 在 10 个随机覆写模式下的逐字节逻辑等价性；
   - **300 代连续写入 + 覆写压测**（超过 256 槽位硬上限）：验证自动触发后缀 Compaction 后，活跃正文槽位与节点槽位始终严格低于预算（`< 32`，永不触顶 256），且 300 代全程逻辑字节 100% 正确、历史死块磁盘空间有界收敛；
   - 故障边界测试：在 Compaction 写新文件后、原子 rename 前注入失败，验证原根与运行态零损坏、无残留半成品文件。
2. **完整 P3 回归 + 新增 Compaction/GC 正确性测试（`tests/p3_compact.py`）**：
   - 原 P3 全套：4 子 32 MiB 8,192 页共享 + 写隔离、`snapshot → 删父 → start snapshot`、`pause → stop → build_from_paused_state`、报告后 32 MiB 匿名页复用竞态、3 故障边界（`seal`/`root`/`ram`）与跨盘 `EXDEV`；
   - **新增 P3-C1（小残余钉死解除铁证）**：第 1 代写 `32 MiB` 大文件 + `16 KiB` 小文件（落在同一封存来源），第 2 代覆写 `32 MiB` 大文件但保留 `16 KiB` 小文件 → 验证触发低存活率选择性 Compaction + Binding Drain 后：`16 KiB` 小文件字节完好、旧 `32 MiB` 来源 `refs` 归 0 并被 `NativeBlockGC` 真正 `unlink`、新 fork 出的子沙箱 100% 共享新紧凑来源的宿主 PFN！
   - **新增 P3-C2（老兄弟沙箱并发保护铁证）**：在 Compaction 前保留 1 个存活老兄弟沙箱，Compaction 后 fork 2 个新子沙箱 → 验证老兄弟可读旧数据不受污染、2 个新子共享新紧凑来源、老兄弟销毁后 `NativeBlockGC` 立即删除旧来源文件且残留为 `0`。

### 4.2 四组核心性能与 Tradeoff 实验（直接服务 FAST 论文 Evaluation）

| 实验编号 | 实验设计 | 对比配置与轮次 | 核心观测指标与回答的科学问题 |
| :--- | :--- | :--- | :--- |
| **F1：`early fork` 加速与三仓库 E1 回归** | `Xarray #6992`、`Sphinx #7590`、`Prettier #6604`（4 并发、7 分支；沿用 E1 完整口径与 `IDAX_REPLAY_DRAIN_HEAD=1`） | OverlayBD vs IDAX（M1.5 基线 vs **fork_compact 新版**），每仓库 **2 轮交替**（优先 Xarray 先做逐开关 A/B，再跑三仓库正式对照）；另补 1 组**无前置 snapshot 的独立 `late fork`** 对照 | 量化 `early fork` 降幅、`prepare_ns`/`handoff_ns`/`freeze_ns` 拆解、独立 `late fork` 真实耗时，并确认 PFN 节省（−15% 至 −36%）、`snapshot` 加速与工具 CPU 持平零退化 |
| **F2：活链多代演化与空间收敛（升级版 E3-Next）** | `Xarray` 基础镜像连续 **12 代**（每代覆写 `16 MiB` 热点 + 写 `16 MiB` 交替槽 + `16 KiB` 持久小文件模拟元数据小残余；每代 fork 2 子验 4096 页共享 → 删父与 1 子留 1 子） | 3 组对照，每组 **2 轮**：<br/>① `GC off + Compact off`<br/>② `Native BlockGC on + Compact off`（复现“小残余钉死整块”）<br/>③ **`Native BlockGC on + Selective Compact on`**（完整闭环） | 对比第 1→12 代的**活链磁盘占用（MiB）**、**退役后宿主 PFN（MiB）**、**活跃来源/节点槽位数**、每代 `capture`/`compaction`/`native_gc` 耗时，证明完整方案实现**磁盘与 PFN 真正收敛到有界平台**，并验证第 1 代与第 12 代新增热点 100% PFN 共享 |
| **F3：DAX 共享语义 Tradeoff 专项（选择性合并 vs 全后缀合并 & 新旧分支共存）** | 构造 2 个高存活热共享层（各 `32 MiB` 活数据，存活率 `>95%`）+ 2 个被覆写淘汰仅剩 `32 KiB` 残余的碎片层（各 `32 MiB` 文件，存活率 `<0.2%`）；合并前保留 1 个老兄弟分支，合并后 fork 2 个新分支 | 对比 **`Selective Compact`（仅合并低存活率层）** vs **`Full-Suffix Compact`（仿 OverlayBD 合并全部运行期后缀）**，各 2 轮 | 精确量化：<br/>1. 老兄弟与新分支共存期，**高存活热层的宿主 PFN 是否产生重复（预期 Selective 0 重复，Full-Suffix 翻倍！）**；<br/>2. Compaction 本身的 I/O 拷贝量与停顿耗时（预期 Selective 极小、Full-Suffix 昂贵）；<br/>3. 2 个新分支间的 PFN 共享率与老兄弟退出后的空间回收量 |
| **F4：256+ 代槽位突破验证** | 在真实存储服务 + 轻量沙箱链上连续推进 **270 代**（或存储服务级 300 代 + 嵌套 VM 级设定 `IDAX_COMPACT_MAX_SOURCES=4` 跑 12 代触发 3 次预算合并） | 开启 `Native BlockGC + Compact` | 给出**突破 256 槽位硬上限**、合并后逻辑全盘一致与退场零残留的铁证 |

---

## 5. 最终反馈报告模板（Codex 完成后写入 `IDAX_sandbox/improvements/fork_compact/experiment/report.md`）

请 Codex 完成后交付可复现脚本、汇总 CSV、SVG 矢量图（`f1-fork.svg`、`f2-convergence.svg`、`f3-tradeoff.svg`）、逐页 PFN 证据与以下结构的完整报告：

```markdown
# IDAX / Firecracker `fork_compact` 优化与验证反馈报告

## 1. Phase 1：`early fork` 根因拆解与定向优化结果
### 1.1 优化前捕获与子分支细粒度拆解（Xarray / Prettier，单位 ms）
| 阶段 | Xarray early（前 → 后） | Prettier early（前 → 后） | 说明与关键计数 |
| :--- | :---: | :---: | :--- |
| `freeze_ioctl_ms` | | | 冻结前 Dirty/Writeback 页数 |
| `seal_root_ms` | | | native seal + guest root ioctl |
| `handoff: ranges_vsock_ms` | | | 往返次数 / 总 extents 数 |
| `handoff: prepare_source_ms` | | | RPC 次数 / 是否与 guest 并行 |
| `handoff: guest_handoff_ms` | | | 交接总页数 |
| `report_free_ms` + `bundle_sync_ms` | | | 报告页数 / fsync 次数 |
| `save_ns` | | | RAM 增量体积 (MiB) |
| 捕获后就绪（含 `child_storage_broker`） | | | 3 子并发区间 |
| **合计 `early fork` 三子就绪** | | | 相对 M1.5 / OverlayBD 变化 |

### 1.2 各项开关独立 A/B 与独立 `late fork`（无前置 snapshot）对照
- 逐项列出 `IDAX_HANDOFF_BATCH`、`IDAX_BUNDLE_BATCH_SYNC`、`IDAX_NATIVE_QUEUES` / `IDAX_PRE_FREEZE_SYNC` 的独立贡献；
- 列出无前置 `repository snapshot` 时 IDAX 与 OverlayBD 的真实 `late fork` 对比。

## 2. Phase 2 & 3：Native BlockGC、Retired Binding Drain 与 DAX 感知后缀 Compaction 实现总结
- **代码改动清单**：按 Firecracker / Guest 驱动 / OverlayBD 存储 / Broker / AgentENV 列出核心文件与补丁；
- **关键不变量核验**：GC 四类 Root、inode + `flock` 校验、前缀保护（`slot 0`）、双触发条件与 `drain_retired` 安全跳过 pinned 页机制；
- **全部新增开关列表与默认值**。

## 3. F1：三仓库端到端公平回归（Xarray / Sphinx / Prettier，2 轮原始值 + 中位数）
| 仓库 | 指标 | OverlayBD | IDAX M1.5（历史参考） | IDAX `fork_compact` | vs M1.5 | vs OverlayBD |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| Xarray / Sphinx / Prettier | `early fork` / `late fork` / `snapshot` / PFN / 文件缓存 / `cgroup peak` / Tool CPU | | | | | |

## 4. F2：12 代活链演化与空间收敛（验证破解“小残余钉死整块”）
| 策略 | 第 1→12 代磁盘增量 (MiB) | 第 1→12 代退役后 PFN (MiB) | 活跃来源/节点槽位峰值 | 单代 capture / compact / native_gc 中位数 (ms) | 首末代热点共享页 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| GC off + Compact off | | | | | 4096 / 4096 |
| Native BlockGC only（无 Compact） | | | | | 4096 / 4096 |
| **Native BlockGC + Selective Compact** | | | | | 4096 / 4096 |

- 明确展示“仅 BlockGC 时因 16 KiB 小残余导致的 `pinned_by_live_root` 现象”与开启 Selective Compact + Binding Drain 后的磁盘/PFN 平台收敛曲线（附 `f2-convergence.svg`）。

## 5. F3 & F4：DAX 共享/碎片 Tradeoff 与 256+ 代槽位突破铁证
- **F3 对比表（Selective Compact vs Full-Suffix Compact）**：老兄弟与新分支共存期的热层 PFN 增量、Compaction 拷贝量与耗时、新分支间 PFN 共享率、老兄弟退出后总磁盘/PFN 回落（附 `f3-tradeoff.svg`）；
- **F4 256+ 代突破证据**：300 代存储层压测 + 嵌套 VM 多轮触发预算合并结果。

## 6. 正确性、清理与边界复核
- P3 全量回归 + P3-C1（小残余解除）+ P3-C2（老兄弟保护）+ Compaction 故障注入：[PASS / FAIL]
- 三仓库终态补丁逐字节相等 + 退出码/pytest 一致 + `O_DIRECT` FD 核验 + 进程/ublk/FD/cgroup 零残留：[PASS / FAIL]
- `check_git_contents.py --all-history` 与新增文件 `< 1 MiB`：[PASS / FAIL]
- 剩余瓶颈与客观局限说明（如仍存在哪些不可压缩开销、单机同盘假设边界等）。
```
