# IDAX 移植到 AgentENV / Firecracker 执行计划

本计划基于 2026-12-06 本地工作树（`baselines/AgentENV` 当前 checkout `29360d3d8bbecaef69ace0d0077cb59b94fb0f15` 及本地 IDAX 存储改动）制定，目标是**以最小工程复杂度在 AgentENV 的 Firecracker 后端上跑通 IDAX 文件系统，并在真实多分支 Agent 沙箱任务中完成与同栈 Firecracker + OverlayBD 的端到端对比观测**。

请 Codex **按 P0 → P1 → P2 → P3 → P4 连续执行**，每阶段满足对应铁证后即自动推进，最后一次性输出完整观测与反馈报告。

## 1. 范围边界与工程红线（Milestone 1 严控范围）

### 1.1 本轮只做（In Scope）

* **平台限定**：`x86_64`、嵌套/本机 KVM、单宿主机、本地不可变只读来源、用户根文件系统（`/dev/vdb` 对应的 `ext4`）。

* **核心链路**：保留上层 `SandboxBackend`（`baselines/AgentENV/src/sandbox/backend.rs`）与全部既有 `aenv` CLI / HTTP API 不变，内部增加存储模式配置（`overlaybd` vs `idax`），完整打通：

  * `start` → `exec` / `upload` / `download` → `stop`

  * `snapshot`（含本机 repository 发布）→ 删除父沙箱 → `start <snapshot>`

  * 直接 `fork`（独立验证，不与 `snapshot` 混测）

  * 同服务进程内的 `pause` → `stop` → `build_from_paused_state`

* **双路径分工**：

  * 用户文件系统（`/dev/vdb` `ext4`、页缓存、镜像与增量层）：走 IDAX native upper、4 KiB radix 共享块索引、只读来源映射与分支页交接；

  * 普通 VM RAM（匿名内存、内核状态、未交接页）：沿用 AgentENV 现有增量内存快照与 File backend（合并后的 memory ublk）恢复。

* **直接继承 Round 3/4 定版结论**：

  * **内置**：交接期 `handoff_source_only` + `handoff_lazy_windows`（交接时跳过紧凑窗口同步 EPT 预填，运行时保持 `eager=true`），恢复时保留有界 `restore ready` 预映射；

  * **不移植**：已证伪或默认关闭的 `sidecar`、`direct-pfn`、`singleflight` 均不带入 Firecracker。

### 1.2 明确推迟到 Milestone 2（Out of Scope，本轮严禁顺手扩展）

* 跨节点稳定 source ID 重绑定、服务重启后的全局租约重建；

* Firecracker / ublk 热池（pool）按能力分组、冷来源限速/计费、DAMON 联动；

  * **重要实验配置要求**：由于 `baselines/AgentENV/config/default.toml` 当前默认开启两类 pool 与 DAMON，**M1 运行与对比实验中必须显式关闭两侧的 pool 和 DAMON**，避免未适配的热池和后台回收干扰正确性与对比公平性。

* 附加盘（`snapshot_volumes`）IDAX 化、旧二进制版本双向兼容读写、`PVM` / `aarch64`；

* **严禁向 Linux `6.1.175` 回移植 IDAX 内核补丁**：本轮统一给 IDAX 的 **Linux `6.19.9`** guest 内核补齐 Firecracker 启动配置，并且 **`Firecracker + OverlayBD` 对照基线也使用同一个 `6.19.9` 内核**。

### 1.3 验收红线

* 禁止引入 SHA256 / 文件哈希校验门禁、复杂自定义校验框架或冗长 corner-case 测试套；统一使用直接字节比较、完整页表/PFN 链路核对与真实任务结果验证。

* 保留原 `overlaybd` 模式可一键切换；不重写 Git 历史，最终通过 `python3 idaxfs/scripts/check_git_contents.py --all-history`。

## 2. 分阶段实施路线（P0 → P4）

### P0：基线锁定、内核适配与设备接入二选一

1. **固定版本快照**：记录当前 `baselines/AgentENV`（`29360d3d`）、Firecracker `1.15.1-patch-v1` fork 构建提交、Host KVM 与 Guest `6.19.9` 源码状态（不按旧 `6c67f92` 说明覆盖本地改动）。

2. **让 IDAX `6.19.9` 内核在 Firecracker 启动**：

   * 在 `idaxfs` 的 `6.19.9` guest 内核配置中补齐 Firecracker 必需项（`CONFIG_VIRTIO_MMIO`、`CONFIG_VIRTIO_VSOCK`、`CONFIG_SERIAL_8250`、`CONFIG_EXT4_FS`；若选 PCI 路线，补齐 PCI / MSI / INTx 所需内核配置）；

   * 验证 Firecracker 可正常挂载 `/dev/vda`（只读 tools 盘）并 `pivot_root` 到 `/dev/vdb`（用户盘），`envd` 就绪且原 `OverlayBD` 模式下 `start/exec/snapshot/fork/stop` 跑通。

3. **PCI vs Platform-MMIO 决策门禁**：

   * 先实查本地 Firecracker fork 的 `src/vmm/src/device_manager/pci_mngr.rs` 及 `baselines/AgentENV/config/default.toml`（注意默认启动参数中存在 **`pci=off`**，走 PCI 路线必须同步移除 `pci=off` 并传入 `--enable-pci`）。

   * 选型核对必须覆盖四项完整能力，缺一不可：

     1. 挂载自定义非 virtio `PciDevice`；

     2. 分配 BAR0 `128 KiB` 控制区与 **64-bit 大容量 BAR2 数据 aperture**；

     3. 现有 guest `idax.c` 使用的 **MSI / INTx 中断**；

     4. PCI 设备状态在 Firecracker snapshot/restore 中的完整保存与恢复。

   * **若四项均顺畅可行**：走 PCI 路线，直接复用 guest 现有 `idax.c` PCI 驱动；

   * **否则**：采用 **Platform-MMIO 设备 + 独立只读 GPA aperture**（拆分 guest `idax.c` 发现层，通过受控启动参数暴露 128 KiB 控制区与保留 GPA aperture，且绝不交给 buddy allocator）。

**P0 通过铁证**：IDAX `6.19.9` 内核在 Firecracker 上成功启动 `tools-image/init` + `/dev/vdb`，在关闭 pool 与 DAMON 后原 `OverlayBD` 模式 `start → exec → snapshot → fork → stop` 跑通，设备接入路线已按四项核对结果拍板。

### P1：Firecracker IDAX 设备与只读来源共享最小闭环

在 Firecracker fork 中用 Rust 移植 IDAX 核心设备（参考 `idaxfs/linux/idax/protocol.h` 与 `idaxfs/linux/qemu/native_window.inc`）：

1. **设备与控制通道**：

   * 实现控制区寄存器、请求完成写回（纳入软件 dirty tracking，防恢复出旧完成序号）与中断；

   * 新增内部 Unix control socket（支持 **`SCM_RIGHTS` 传递只读来源 FD**，不走无法传 FD 的 HTTP JSON），用于注册/释放来源 FD、切换交接期窗口策略（`eager=false/true`）与下发有界 `restore ready` 提示；

   * 按实际需要补齐 Firecracker seccomp 白名单（仅放行必需的 `mmap`/`madvise`/KVM ioctl）。

2. **只读 Aperture 与宿主物理页共享**：

   * 在 Firecracker 进程预留连续只读 HVA 窗口，将本地不可变来源文件以只读 `MAP_PRIVATE` + `PROT_READ` 映射进窗口，通过**单个或少量固定只读 KVM memslot** 暴露给 guest（绝不按文件/4 KiB 窗口消耗 memslot，绝不暴露给普通 `GuestMemory` RAM 导出或 virtio DMA）；

   * 移植 binding/generation/token 校验、短期 `read` 窗口、1 GiB 紧凑 `mmap` 窗口、MMU notifier/TLB 同步，以及现有 Host KVM 补丁（`kvm-source-mapping.patch`）的来源登记与有界邻页预映射；

   * 保持按需元数据分配，确保 `read` 长期设备描述为 `0`，紧凑 `mmap` 维持低元数据（无整段 aperture 提前建 `struct page`）。

**P1 通过铁证（完整访问路径验证）**：启动两个独立 Firecracker VM，对同一**非零只读来源文件执行 `mmap` 并逐页触碰**，沿 **`文件偏移 → guest PTE/GPA → VMM HVA → host PFN`** 完整链路核对，证明两个 guest 实际访问的是同一个宿主物理页 PFN（注意：普通 `read` 拷贝进用户态匿名缓冲区的副本本来就是私有的，不以用户缓冲区 PFN 判共享）；随后其中一个 VM 写入同一文件，确认另一 VM 读到的内容丝毫不受污染。

### P2：接入 AgentENV 新建与销毁路径（单沙箱真实命令跑通）

1. **存储模块复用与整理**：

   * 将 `idaxfs/src/bin/support/native.rs` 与 `baselines/AgentENV/storage/overlaybd` 中的本地补丁收口为清晰接口（避免 workspace 循环依赖）；首期沿用每沙箱独立 native 存储子进程。

   * 镜像物化与基础根缓存：对 OCI 转换出的不可变基础层在本地物化一次并缓存 `compile_native_index` 生成的 radix 根（确保同宿主机多 VM 打开同一受管 inode，启动发布文件记录数为 `0`）。

2. **常驻 Guest Helper 与安全超时语义（防冻结 `/` 死锁及快照错位）**：

   * 在 `tools-image/` 中内置轻量静态 helper（二进制跑在只读 `/dev/vda` 挂载点，日志/状态放 `tmpfs`，预先打开 `/dev/idax-control` 与目标挂载点 FD），封装 `block-root` 关联、页交接、`FIFREEZE`/`FITHAW` 与空闲页报告；

   * **严禁无条件“超时自动解冻”**：若捕获期间发生超时或控制器断开，**必须先使当前捕获事务失效（带事务 ID）、严禁继续发布该快照**，只有在确认已回退或恢复到一致的根与 upper 之后才允许解冻，杜绝“封层后、RAM 捕获前解冻导致磁盘与 RAM 不一致”的隐患。

3. **`start` 与 `stop` 接入**：

   * `start`：绑定基础来源租约 → 启动 native upper / ublk（作为 `/dev/vdb`）→ 启动 Firecracker 并通过 `SCM_RIGHTS` 传入来源 FD → helper 将 `block-root` 关联到 `/dev/vdb` 的 `ext4` 后再报告 ready；

   * `stop`：幂等释放 Firecracker、ublk、native 子进程、来源租约与临时目录。

**P2 通过铁证**：使用标准 `aenv start → aenv exec → aenv upload/download → aenv delete` 跑通单沙箱真实命令，验证基础只读页 `mmap` PFN 共享生效且销毁后宿主机无残留进程/ublk/FD。

### P3：重构公共捕获入口、Repository 同盘发布、显式零覆盖 RAM 与多路 Fork

1. **重构整个公共捕获入口（含 `pause_to_dir()`、`snapshot`、`fork`，而非只改 `snapshot_to_dir()`）**：
   * 当前 `baselines/AgentENV/src/sandbox/firecracker/sandbox.rs` 的 `pause_to_dir()` 会先暂停 vCPU 再调用 `snapshot_to_dir()`，导致 guest helper 无法执行冻结、交接与页报告。必须**将暂停 vCPU 移到 guest 交接完成之后**，统一抽出公共 capture（带事务 ID），返回**“VM 已暂停、产物完整且受租约保护”**的中间状态，并将 IDAX 恢复信息同步写入 `FirecrackerSnapshotConfig` / `FirecrackerPausedState`（而非仅写入 `manifest`）：
     1. 串行化捕获屏障，helper 冻结 `/dev/vdb`（`ext4`）完成 writeback/journal/FLUSH；
     2. native 后端持独占屏障排空 I/O、原位封存当前 upper、切换新 upper、原子发布新 radix 根；
     3. VMM 登记新增只读来源 FD，helper 切换 guest 根；
     4. **交接期策略生效**：关闭新紧凑窗口同步预填（`handoff_lazy_windows`）并跳过父 VM 整段 EPT 预填（`handoff_source_only`），执行 clean `order-0` folio 交接与写保护/TLB 同步（跳过 DMA pin/`mlock` 等，保留 `MAP_PRIVATE` 匿名副本），完成后在 `finally` 恢复 `eager=true`；
     5. 执行 guest free-page reporting；
     6. **暂停 vCPU + 设备侧停止修改屏障**：暂停 vCPU 的同时，通过捕获屏障排空并停止全部会修改 guest RAM 的 VMM 异步任务（新增 IDAX worker、控制 socket 操作与完成序号写回）；遵循 Firecracker 既有顺序，先准备并保存设备状态（含 IDAX GPA、binding/generation、窗口坐标/token、完成序号），再保存 KVM 状态，随后在**完全静止的内存视图**上导出增量普通 RAM。
   * **公共 capture 返回后按操作分别收尾（不混为一谈）**：
     * `pause`：保持 VM 暂停状态与受租约保护的 `FirecrackerPausedState`，不恢复父 VM、不发布到 repository；
     * `snapshot`：恢复父 VM 并由 helper 解冻，将产物交由本机 repository 发布；
     * `fork`：恢复父 VM 并由 helper 解冻，直接基于受租约保护的捕获产物派生子沙箱，无需强制走 repository 发布。

2. **关键正确性机制：无竞态的显式 `zeroed` 增量 RAM 导出（区分 ZERO 与 HOLE）**：
   * **明确最终丢弃态判定，杜绝页面复用竞态**：`fsfreeze` 不阻止匿名内存、页表或网络缓冲在步骤 5（报告）与步骤 6（暂停 + 设备停止屏障）之间重新分配并写入；且 `dirty=0` 仅表示某时间段无写入，不等于页面处于丢弃态。因此严禁按暂停前历史记录直接写零，仅对**在完全静止视图上明确判定仍处于丢弃态、且合并 KVM dirty bitmap 与 VMM 软件写入记录均确认无后续写入**的页面生成显式零覆盖；**无法证明安全的页面一律正常保存，并在报告中输出实际跳过写零的页数**。
   * **区分 ZERO 与 HOLE，复用 OverlayBD 已有 `zeroed` mapping**：在 LSMT 增量层中，无记录（HOLE）表示继承父层，只有显式 ZERO 才能覆盖父层旧页；当前 File backend 接收的是合并后的 memory ublk，不直接解释各层 HOLE。因此在内存导出和层合并处**优先复用 `baselines/AgentENV/storage/overlaybd/src/lsmt/file/readwrite.rs` 中已有的 `zeroed` mapping**（并显式处理 guest **`GPA → RAM image_offset`** 转换），避免另造恢复格式。

3. **本机 Repository 发布/解析（同文件系统保持 inode 约束）与单机租约**：
   * 接入 `baselines/AgentENV/src/snapshot/repository/backends/posixfs/artifacts.rs` 的发布与解析路径：显式保留 IDAX native 根、radix 索引、不可变来源身份与路径，避免 repository 提取逻辑层/重生配置时丢失 IDAX 元数据。
   * **保持 inode 硬约束（禁止静默复制）**：现有 `hard_link_or_copy_managed_layer` 在跨文件系统时会静默复制并改变 inode，破坏本机 `(device, inode)` 共享身份。M1 明确要求**来源存储目录与相关 repository 目录位于同一文件系统**，仅通过保留原文件或 hardlink 维持身份；无法保持身份时直接报错失败，严禁静默复制。
   * 在当前进程租约（`RuntimeArtifactSet`）中纳入 IDAX 根引用的全部正文来源与索引文件，确保删除父沙箱不误删存活子沙箱或保留快照的来源。

4. **恢复与批量 Fork（`start <snapshot>` / `POST /sandboxes/<id>/fork`）**：
   * 校验来源与索引完整，为每个子沙箱创建独立 upper/ublk；
   * 在 Firecracker snapshot load 阶段通过 `SCM_RIGHTS` 恢复来源 FD、重建相同 GPA aperture 与设备状态；
   * 用 File backend 加载合并后的 memory ublk（`resume_vm=false`），下发有界 `restore ready` 预映射，恢复网络/vCPU，helper 幂等解冻后报告 ready。

**P3 通过铁证（5 项集中验证，无冗余套壳）**：

1. **独立验证 `snapshot` 与 `fork`**（因 `fork()` 会重新捕获父沙箱，必须分开测）：

   * **直接 `fork`**：父沙箱生成 32 MiB 非零新文件 → 直接调用 `fork` 派生 4 个子沙箱 → 用 `mmap` 完整链路校验 4 个子沙箱读取该 32 MiB 文件共享**同一宿主 PFN** 且来自**本次新封存来源**，各自改写互不污染；

   * **`snapshot` 发布与独立恢复**：`aenv snapshot create` 拿到 snapshot ID → **销毁父沙箱** → 从该 snapshot ID `aenv start <snapshot>` 启动子沙箱，确认新生成的 32 MiB 文件可读、共享正常且可继续写入与二次 snapshot。

2. **`pause → stop → build_from_paused_state` 闭环**：在同服务进程内验证一次暂停、停止、从 paused state 恢复并继续执行。

3. **页面复用竞态专项验证**：构造“free-page reporting 后、vCPU 暂停前重新分配并写入匿名页，再 snapshot 恢复”的场景，确认恢复后该页数据完整无丢零。

4. **最小 3 边界故障验证**：仅覆盖**封层失败、切根后失败、RAM 保存失败**三个边界，确认不产生半成品快照且不永久冻结 `/`（无法安全恢复时按契约返回 `Terminal`）。

### P4：真实 Agent 沙箱效果观测与公平对照

### 统一实验控制条件（确保同平台公平对照）

在对比 **`Firecracker + OverlayBD`** 与 **`Firecracker + IDAX`** 时，双方必须严格统一以下全部条件，不能仅统一内核：

* 固定物理 CPU 频率、关闭 KSM；

* **显式关闭两侧的 Firecracker pool、ublk pool 与 DAMON**；

* 统一使用同一 `6.19.9` guest 内核、同一 balloon / dirty tracking / 压缩 / 缓存预热条件、同一 virtio 传输方式（如均开启或均关闭 `--enable-pci`），以及一致的正文 `O_DIRECT` + durable `FLUSH`/`FUA`。

### 观测场景（串行、交替顺序、跑 2 轮并在报告中同时列出两轮原始样本）

1. **确定性多分支真实仓库任务（必跑）**：

   * 选取 1–2 个仓库已有真实工作负载（优先 `Xarray #6992` BPO/GRPO 或 `Prettier #14400`，**4 路或 7 路并发分支**，含中途 snapshot + 二次 fork）；

   * 采集：宿主物理内存 PFN 并集、`cgroup memory.peak`、文件缓存物理并集、冷启动 `start`、`snapshot`（拆解 `pause`/`handover`/`save`/`GC`）、子分支 `restore`/`fork` 就绪时延、工具累计墙钟与工具 CPU。

2. **真实 Agent 沙箱试跑（按本机可用入口执行）**：

   * 复用仓库内实际存在的 AgentENV 实验/任务入口（如 `moti/experiments/run.sh` 或本机已有的 Agent 模板配置；若无在线 API Key 则使用已有真实任务轨迹回放），观察长会话稳定性、总 PFN 水位与销毁后资源零残留。

## 3. 最终反馈报告模板（Codex 完成后一次性输出）

```
# IDAX 移植到 AgentENV (Firecracker) Milestone 1 反馈报告

## 1. 架构落点与关键决策
- **设备接入路线**：[PCI (`--enable-pci`, 移除 `pci=off`) / Platform-MMIO + 四项核对结果]
- **内核与构建基线**：Guest `6.19.9`、Firecracker 提交、Host KVM 状态
- **显式 `zeroed` 增量 RAM 实现**：说明暂停+设备停止屏障后的丢弃态判定（KVM+VMM 写入合并）、实际跳过写零页数、OverlayBD `zeroed` mapping 复用与 `GPA → image_offset` 映射方式
- **Repository 接入方式**：说明 `artifacts.rs` 如何保留/恢复 native 根、索引与来源路径，以及同文件系统硬链接/禁止静默复制的校验结果
- **主要改动文件清单**：[按 Firecracker / AgentENV / Repository / Guest Helper / IDAX 存储列出]

## 2. 里程碑铁证核验（P0 → P3）
- **P0（6.19.9 启动 + 设备选型 + 关闭 pool/DAMON 基线）**：[PASS/FAIL]
- **P1（双 VM 非零 `mmap` 完整链路 `文件偏移→guest PTE/GPA→VMM HVA→host PFN` 共享 + 写隔离）**：[PASS/FAIL]
- **P2（`aenv` CLI 单沙箱闭环 + 清理 + 超时作废事务保护）**：[PASS/FAIL]
- **P3-1（直接 `fork` 4 路增量 32 MiB 新封存来源 PFN 共享 + 写隔离）**：[PASS/FAIL]
- **P3-2（`snapshot create` → 删父 → `start <snapshot>` 独立恢复）**：[PASS/FAIL]
- **P3-3（同进程 `pause → stop → build_from_paused_state` 恢复）**：[PASS/FAIL]
- **P3-4（报告后重分配写入竞态验证 + 封层/切根/RAM 失败 3 边界）**：[PASS/FAIL]
- **仓库检查**：`check_git_contents.py --all-history` -> [PASS/FAIL]

## 3. 真实沙箱端到端对比（统一控制变量，列出两轮原始样本与中位数）
- **统一配置确认**：pool=off | DAMON=off | kernel=6.19.9 | virtio 传输=___ | balloon/dirty/O_DIRECT/durable=一致

| 场景 | 指标 | FC + OverlayBD（R1 / R2 / 中位数） | FC + IDAX（R1 / R2 / 中位数） | 中位数变化 |
| :--- | :--- | :---: | :---: | :---: |
| 多分支真实任务 | 冷启动 `aenv start` (ms) | | | |
| 多分支真实任务 | `aenv snapshot` 总耗时 (ms) | | | |
| 多分支真实任务 | 其中 `pause` / `handover` / `save` (ms) | | | |
| 多分支真实任务 | 子分支 `restore` / `fork` 就绪 (ms) | | | |
| 多分支真实任务 | 总物理内存 PFN 并集 (MiB) | | | |
| 多分支真实任务 | 文件缓存物理并集 (MiB) | | | |
| 多分支真实任务 | `cgroup memory.peak` (MiB) | | | |
| 多分支真实任务 | 工具累计墙钟时间 (s) | | | |
| 多分支真实任务 | 工具 CPU (s) | | | |

## 4. 真实 Agent 任务观测与清理核验
- 任务入口 / 并发路数 / 内存配置：
- 任务完成状态与产出校验（`patch.diff` / 测试结果）：
- 全程物理内存水位与销毁后宿主机残留检查（Firecracker 进程 / ublk / FD / cgroup）：

## 5. Firecracker 环境下暴露的新现象与 Milestone 2 建议
- [对比此前 QEMU 实验，客观列出 Firecracker + AgentENV 中的差异、剩余短板与后续建议]

```