# 02. 核心接口与协议手册（Interfaces & Protocols）

> **一句话理解本章**：IncrementalDAX 跨越 Guest 内核、VMM、Host KVM、Rust 存储服务与上层沙箱编排层。本章汇总全栈每一层之间的**精确接口契约、命令字、协议字段与环境变量开关**，既方便调试排查，也为新增消融实验提供完整开关字典。

---

## 1. Guest 内核接口（`/dev/idax-control`、参数与启动项）

### 1.1 `/dev/idax-control` 核心 Native Ioctl（`idaxfs/linux/idax/uapi.h`，Magic `'I'`）
Guest 侧所有根挂载、驻留页枚举、交接与诊断均通过字符设备 `/dev/idax-control`（权限 `0600`）完成：

| Ioctl 宏名 | 编号 | 结构体 | 核心用途 |
| :--- | :---: | :--- | :--- |
| `IDAX_NATIVE_BLOCK_ROOT` | 57 | `struct idax_block_request` | 事务化发布/提交/中止版本根（`begin → resources → mutable → commit/abort`），支持 `block_index` 按需解析 |
| `IDAX_NATIVE_CATALOG_RANGES` | 53 | `struct idax_catalog_ranges` | 冻结挂载点下按 `(ino, page, mode, epoch)` 游标枚举当前活跃驻留页（`mode=1` resident，`mode=2` hot） |
| `IDAX_NATIVE_CATALOG_HANDOFF` | 54 | `struct idax_catalog_request` | 批量将当前集合中的洁净普通页交接为只读来源映射（Firecracker `guest-helper` 调用命令码 `0xc0204936`） |
| `IDAX_NATIVE_INSTALL` | 41 | `struct idax_native_install` | 单文件坐标安装不可变范围（`flags = IDAX_NATIVE_HANDOFF(1)` 保留已有共享与空缺项，64 页批次） |
| `IDAX_NATIVE_CATALOG` / `CHANGES` / `STATE` | 49 / 50 / 51 | `struct idax_catalog_request` | 挂载级目录记录发布、本代变更枚举与目录状态查询 |
| `IDAX_NATIVE_STATUS` / `RANGES` / `DUMP` | 42 / 45 / 46 | `idax_native_{status,ranges,dump}` | 查询单个文件 FD 的共享页/私有页数、共享范围数、内存开销及逐页坐标导出 |
| `IDAX_NATIVE_PROFILE` / `HANDOFF_PROFILE` | 43 / 44 | `u64 values[10 / 8]` | 读取热路径与交接分阶段诊断计数（需开启 `profile=1`） |
| `IDAX_LIGHTWEIGHT_STATS` / `TAIL_STATS` | 55 / 56 | `u64 values[16 / 8]` | 轻量窗口、短期 read 与尾页统计 |
| `IDAX_MEMMAP_STATS` | 40 | `struct idax_memmap_stats` | 查询当前已登记的 `struct page` 数量、元数据字节数与登记区间数 |

*(注：标准 `ext4` 无需自定义 mount 选项，IDAX 目录通过 `IDAX_NATIVE_BLOCK_ROOT` 动态挂接到超级块 `sb->s_idax_catalog`；编号 1–39 为早期 A9–P20 视图/池 ioctl。)*

### 1.2 Guest 内核模块参数与启动参数
- **`native_cache` 模块参数**（`/sys/module/native_cache/parameters/`）：
  - `compact_windows`（启用 1 GiB 紧凑 mmap 窗口）、`short_read`（启用 `< 512 KiB` 短期 read 窗口）、`tail_read`、`tail_full_page_files`、`tail_small_files`、`tail_read_only`、`tail_exec_fallback`、`demand_batch`、`cache_source_policy`、`source_policy_epoch`、`profile`（诊断时钟，正常实验关闭）。
- **页回收与设备描述参数**：
  - 保存流程向 `/sys/module/page_reporting/parameters/checkpoint_flush` 写入 `1`，同步推进最多 16 轮报告。`checkpoint_flush_passes` 记录推进轮次。当前评测的通知门槛与遍历范围见[空闲小块报告](#14-空闲小块报告)。
  - `idax.lazy_memmap=1`：按需 2 MiB `dev_pagemap` 登记（Firecracker 默认自动附加）。
  - `idax_fault_around_pages`（默认 `64`）、`idax_write_check_fast`（默认 `true`）。
- **Firecracker Platform-MMIO 内核启动参数**（由 Firecracker 自动附加）：
  ```text
  idax_mmio=<control_hex>,<aperture_hex>,<capacity_hex>,<gsi> memmap=<capacity_KiB>$<aperture_hex> idax.lazy_memmap=1
  ```
  典型值：`control=0xc0020000`（128 KiB），`aperture=0x4000000000`（64 GiB），`gsi=5`。

---

### 1.3 按写入索引交接与独立归还

[索引交接 guest](../../evaluation/setup/README.md#索引交接-guest) 沿用原有 ranges 和 handoff 接口。冷启动时 `native_cache` 的 `handoff_mode=0`、`discard_handoff=N`、`clear_cache=N`。新建 IDAX 批次的 C 路由[执行器](../../evaluation/workloads/runner/run.py)选择 [indexed](../../evaluation/workloads/runner/vm/host_source.py)，设置并读回 `handoff_mode=3`、`discard_handoff=Y`，保持 `clear_cache=N`。只有正式对照 D 开启保存时清缓存。核对运行中的分支，冷启动值只能说明初始状态。

- [`handoff_mode`](../../idaxfs/linux/idax/native_handoff.inc) 决定如何发现候选。0 用驻留集合，2 维护逐页版本与写回提示，3 维护当代写入位图。非零模式要求有 ext4 钩子，启用后禁止中途切换。位图记录成功缓冲写覆盖的坐标和可写映射故障的候选坐标。写故障可能早于实际改写，重复登记合并到同一位。文件布局失效或 inode 退出会撤销当代文件登记。
- [文件页移除钩子](../../idaxfs/linux/patches/linux-indexed.patch)在普通页退出文件缓存时撤销当代对应位，空窗口和空文件记录立即释放。再次写入会重新登记。封存的位图只读，冻结后离开的页由安装点跳过。模式 3 的 `handoff_counts` 中 `reject` 统计实际清掉的位，旧模式 2 在同一位置统计被拒绝的写回提示。
- [模式 3 的查询](../../idaxfs/linux/idax/native_candidates.inc)按冻结代、inode 号和代次访问位图，每 64 页一段，跳过空洞。通过 ext4 区间和已提交块树确定不可变来源。用户态传回的范围必须重新匹配位图、长度、绑定、代次及偏移。发现候选时不遍历文件页。安装时仅对指定位置实际取得并锁住的合格普通页执行替换，保留写保护和失效同步。直接保留安装时形成的对齐条目，跳过旧的整段压实遍历。
- [`discard_handoff`](../../idaxfs/linux/idax/native_discard.inc) 决定是否定向归还被替换的旧 RAM，与候选来源独立。开启后仅处理已成功安装且通过独占检查的页。guest 同步等待 VMM，暂停时重验，失败时保留常规 RAM 处理。原逐页采样、超时和复用注入仍限旧模式 2。以 `discard_counts` 中的确认、忙页和失败数核账。一个父根的计数在每个后继中都会出现。

---

### 1.4 空闲小块报告

当前默认 guest 使用 `page_reporting.page_reporting_order=6`。4 KiB 页下，常规释放通知门槛为连续 64 页，即 256 KiB。首次 indexed 非清除保存时，原工作线程可以从设备支持的最低阶开始处理已空闲块。保存结束后，原有通知和未完成的报告工作继续触发后台处理。没有独立的周期扫描。若只释放小块且没有报告工作待处理，宿主可能暂时收不到报告。

| `/sys/module/page_reporting/parameters/` 下的字段 | 解释 |
| --- | --- |
| `page_reporting_order` | 常规通知门槛。允许报告更小的空闲块时该值仍为 6 |
| `checkpoint_small_pages` | 在保存轮次中成功报告的低阶块，按基础页累计。同一检查点的多个后继会继承同一份计数 |
| `live_small_pages` | 后台轮次中成功报告的低阶块，含共同前缀和可能的重报。按分支保留，不能跨分支求和 |

[实现](../../idaxfs/linux/idax/standard-kvm/live-report.patch)在每轮开始时决定计数归属，低阶后台批预算约为相应链表的四分之一。保存与高阶保持原十六分之一预算。[默认补丁](../../idaxfs/linux/idax/standard-kvm/batched-report.patch)将通知合并延迟恢复为 2 秒。这个延迟不要求工具或终验额外等待。报告的是伙伴系统里的空闲块，与交接时定向归还旧页、DAMON 淘汰文件缓存分别核算。示例见[保存计数](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/free.csv)和[后台计数](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/live.csv)。

## 2. VMM 硬件寄存器 ABI（`idaxfs/linux/idax/protocol.h`）

QEMU PCI 设备（BAR0 `128 KiB` + BAR2 `4 GiB`）与 Firecracker Platform-MMIO 设备（`128 KiB` 控制区 + `64 GiB` aperture）共用完全一致的小端 64 位寄存器 ABI（`IDAX_VERSION = 2`）：

| 寄存器偏移 | 宏名 | 含义与操作语义 |
| :---: | :--- | :--- |
| `0x00` | `IDAX_REG_VERSION` | 只读协议版本号（固定为 `2`） |
| `0x08` | `IDAX_REG_CAPACITY` | 只读 aperture 总字节容量（QEMU `4 GiB`，Firecracker `64 GiB`；顶部 `1 GiB` 为紧凑窗口） |
| `0x10` / `0x18` | `IDAX_REG_SELECT` / `GENERATION` | 选中目标 binding 槽位号（`0..1023`）与期望代次 |
| `0x20` / `0x28` | `IDAX_REG_HOLD` / `RESULT` | 写入 `1`（`ACQUIRE`）或 `2`（`RELEASE`）增减 binding 引用计数；`RESULT` 返回 errno |
| `0x30` | `IDAX_REG_PREPARE` | 提交 64 字节异步准备 DMA 槽位（2 个槽位：demand + forecast；总在途上限 `16 MiB`；支持 `IDAX_MAP_HINT*` 同步/异步策略提示） |
| `0x38` | `IDAX_REG_COMPLETE` | 异步完成槽位掩码（写 1 清除中断） |
| `0x40` | `IDAX_REG_WINDOW` | 同步窗口 DMA 请求地址：载荷含 `(op, binding, generation, source, length, alias, token, errno)`；`op`: `1=MAP`, `2=UNMAP`, `3=PREPARE` |
| `0x1000..` | `IDAX_TABLE` | 1,024 条 × 64 字节只读绑定描述符表（`READY`/`OFFSET`/`LENGTH`/`GENERATION`/`LAYER`/`REFS`/`FILE_OFFSET`/`FLAGS`） |

---

## 3. Host KVM 扩展接口（`kvm-source-mapping.patch`）

本节适用于使用宿主扩展的版本。当前标准 KVM 评测用 `host_source=off`，通过 [VMM 只读内存槽](../../IDAX_sandbox/src/firecracker/idax.rs)访问封存来源，不依赖以下私有 ioctl。

- **`KVM_IDAX_SOURCE`**（VM 级 ioctl，命令码 `_IOW(KVMIO, 0xe1, struct kvm_idax_source_args)` = `0x4028_aee1`）：
  - `flags=0`：注册只读来源的预取范围；
  - `flags=1`：注销来源范围并清理关联保留提示；
  - `flags=2`：切换有界模式；
  - `flags=3 / 4`：设置 demand 边界（`4` 同时写入有界保留提示红黑树，上限 `4,096` 个区间）；
  - `flags=5 / 9`：查询提示统计与重缺页预读统计；
  - `flags=6 / 7`：登记/遗忘别名提示；
  - `flags=8`：清空全部提示（冷缓存实验用）；
  - `flags=10`：暂停态下按 FIFO 顺序导出有界提示快照（供恢复重放）。
- **`KVM_PRE_FAULT_MEMORY`**（标准 vCPU ioctl，命令码 `0xc040_aed5`）：在运行时紧凑窗口安装或子分支 `restore-ready` 阶段提前填充只读 EPT。

---

## 4. VMM 控制面协议：QEMU QMP vs Firecracker Unix Socket

### 4.1 独立 `idaxfs`：QEMU QMP 命令（`idaxfs/linux/qemu/idax.json`）

| QMP 命令 | 关键参数 | 功能说明 |
| :--- | :--- | :--- |
| `x-idax-bind` / `x-idax-bind-ranges` | `layer`, `fdname`, `lease-fdname`, `ranges` | 经 `getfd` 接收只读来源 FD 与租约 FD，绑定至 aperture 槽位（失败自动回滚） |
| `x-idax-unbind` / `x-query-idax` | `index`, `generation` / `*include-retired` | 在引用归零后解绑槽位 / 查询当前所有绑定与引用状态 |
| `x-idax-window-policy` | `eager: bool` → 返回原 `{eager}` | **Round 3 核心接口**：动态切换紧凑窗口同步 EPT 预填策略，控制器在 `handoff` 的 `try/finally` 中成对调用 |
| `x-idax-prefault-data` | `fdname`（封存 `memfd` `IDAXPFT1`）, `*source-fdname`, `*source-only` | 批量预热来源；`source-only=true`（**Round 2 核心**）仅做 `MADV_WILLNEED` 预读，不建父 VM EPT（`calls=0`） |
| `x-idax-source-policy` | `enabled`, `ranges`, `*dense-hint-bytes` | 配置 2 MiB 对齐密集窗口与大页密度阈值（默认 `64 KiB`） |
| `x-idax-register-sources` / `x-idax-query-mapping` | — | 快照加载后重新登记来源缺页策略 / 查询窗口、预读、提示与 EPT 统计（`IdaxMappingStats`） |

当前 `idaxfs` 默认特性开关见 [lightweight-features.json](../../idaxfs/linux/qemu/lightweight-features.json)：启用 `range_query`、`handoff_source_only`、`handoff_lazy_windows`、`window_eager_prefault`、`compact_windows`、`short_read`、`block_index`、`tail_read`、`tail_full_page_files`、`retained_hints`、`restore_hints`、`hint_prefault`（`hint_prefault_limit = 2097152`），关闭 `prefault_profile`、`resident_reads`、`hybrid_upper`。

### 4.2 沙箱移植版 `IDAX_sandbox`：Firecracker Unix Control Socket（`IDAX_CONTROL_SOCKET`）
采用按行 JSON 协议（单行上限 `8 MiB`），在 `bind` 时通过 ancillary `SCM_RIGHTS` 传递 1 个只读文件描述符：

| `op` 字段 | 请求参数 / FD | 响应与语义 |
| :--- | :--- | :--- |
| `query` | 无 | 返回设备完整 `state`、aperture `hva`、`source_hints`、`quiesced`、`restoring`、`memslots`（恒为 `1`）及计数 |
| `bind` | `index, generation, offset, length, file_offset, layer` + **1 个 `SCM_RIGHTS` FD** | 校验 `O_RDONLY` 与只读权限，将来源 `MAP_PRIVATE\|MAP_FIXED\|PROT_READ` 映射进 aperture 并返回 `Binding` |
| `eager` | `enabled: bool` | 交接期临时关闭/恢复紧凑窗口同步 EPT 预填 |
| `prepare-source` / `prepare-source-batch` | 单条或批量 `(index, generation, offset, length)` | source-only 范围校验与只读预读准备；`prepare-source-batch` 将整批交接区间合并为单次 RPC 并可与 guest `handoff` 流水线重叠 |
| `release` | `index, generation` | 引用为 `0` 时释放退役绑定并清理关联 hints 与映射（guest 侧经 `native_drain.inc` 排空后若仍存在 GUP pin 则保守保留） |
| `restore-ready` | `prefault_budget_bytes`（页对齐，`0..=16 MiB`，默认 `128 KiB`） | 校验全部绑定、恢复全部窗口 VMA 与 KVM source hints，并在预算内同步预填 EPT，返回分阶段耗时（`hint_ns` / `window_map_ns` / `prefault_ns`） |

**Firecracker HTTP API 扩展**：
- `GET /vm/dirty-memory-ranges`（需处于 `VmState::Paused`）：在静止屏障上返回带 `zeroed` / `discarded` 标志的 `DirtyMemoryRange` 列表及 `skipped_zero_pages` 计数。

---

## 5. Rust 存储服务 CLI 与控制协议

### 5.1 命令行子命令（`idax-overlaybd` / `IDAX_sandbox` 的 `idax-native`）
集成构建生成 `IDAX_sandbox/build/integrated/cargo/release/idax-native`。尖括号标出应替换的参数，方括号标出可选参数。

```text
# 1. 初始化 native 混合存储目录（从已有 radix 根或 lower 层创建）
idax-native native-init-hybrid <DIR> <SIZE_BYTES> --block-root <ROOT_JSON>

# 2. 启动 ublk 块设备守护进程并监听 <DIR>/control.sock（就绪后写 <DIR>/ublk.json）
idax-native native-serve <DIR> [QUEUES]

# 2b. rust_broker 默认合并启动：同一 native.lock 下完成初始化（直写 ioEngine=2）并服务，通过管道回传就绪 JSON
idax-native native-serve-hybrid <DIR> <SIZE_BYTES> --block-root <ROOT_JSON> [QUEUES] [--ready-fd <FD>]

# 3. 异常清理孤儿 ublk 设备（调用前必须核对设备身份，防止误删被复用的编号）
idax-native native-remove <DEVICE_ID>

# 4. IDAX_sandbox 专属：查询 OCI 镜像逻辑大小 / 一次性物化 OCI 基础层为 native radix 根
idax-native size <GLOBAL_JSON> <IMAGE_JSON>
idax-native materialize <GLOBAL_JSON> <IMAGE_JSON> <OUT_DIR> <SIZE_BYTES>
```

### 5.2 运行期 Unix Socket 控制协议（`<native_dir>/control.sock`，JSON + `SCM_RIGHTS`）
- `block-root`（分页游标 `cursor`, `mutable_cursor`）：返回版本根 JSON、正文/节点来源只读 FD（经 `SCM_RIGHTS`）及 `mutable` 覆盖区间；
- `checkpoint`：获取独占 `RwLock` 屏障 → 刷盘原位封存当前 upper → 切换新 upper → CoW 更新 radix 索引并原子发布；
- `metrics` / `resident-metrics`：返回读写/FLUSH/封层统计；
- `shutdown`：优雅退出并自动移除对应 `ublk` 设备。

---

## 6. AgentENV、Broker、Guest Helper 与全部环境变量开关

### 6.1 AgentENV 外部与内部接口
- **外部接口零变更**：标准 `aenv start` / `aenv exec` / `aenv upload` / `aenv download` / `aenv delete` / `aenv snapshot create` 及 `POST /sandboxes/<id>/fork` 保持完全原样。
- **内部节点配置**由 [configure.py](../../IDAX_sandbox/scripts/configure.py) 根据构建清单生成。以下是常规 `--backend idax-full` 的基础模板。[评测运行时](../../evaluation/AgentSandboxBench/scripts/evaluation_runtime.py)按实际安装解析制品，标准 KVM 默认目标将 `idax_require_kvm_source` 设为 `false`。`agentenv-upstream`（A）沿用上游协议，不写 `storage_mode`、`idax_*` 或 `body_direct_io`。
  ```toml
  [firecracker]
  storage_mode = "idax"
  idax_broker = ".../scripts/broker.py"
  idax_native = ".../build/integrated/cargo/release/idax-native"
  idax_cache = ".../runtime/idax-full/<run_id>/native-cache"
  idax_require_kvm_source = true

  [ublk.overlaybd]
  body_direct_io = true              # C 的正文文件使用 O_DIRECT
  ```
  A 的常规配置默认启用 DAMON。公平对照批次锁定正文直接 I/O 与 DAMON，具体见[运行配置](../../evaluation/workloads/runner/README.md#调整-a-的读取与回收策略)。

  空闲页报告状态从运行中的 VMM 核对，配置中不注入 `free_page_reporting`。常规调试配置和评测批次的 guest 参数分别核对。当前[评测回读](../../evaluation/workloads/runner/vm/damon.py)要求 `damon_reclaim.enabled=Y`、`skip_anon=Y`。标准 KVM 评测通过已校验的构建选择宿主策略。

### 6.2 每沙箱 Broker（`work/idax-broker.sock`）与 Guest Helper（`AF_VSOCK :10555`）
- **Broker JSON 操作**：`fresh`（首次冻结并安装初始根）、`capture`（含 `destination`，执行冻结→封层→切根→交接→report→同盘 hardlink 打包）、`restore-ready`（绑定来源 FD + 恢复窗口/预填）、`thaw`（重连 VSOCK + `restore-transaction` 核验后解冻）、`metrics`、`probe-mmap`、`verify-reuse`、`stop`。
- **Guest Helper VSOCK 操作**（连接后先发 `CONNECT 10555\n`，收到 `OK ...` 后行式 JSON 交互）：
  `status`、`freeze`（`tx`）、`invalidate`（`tx`）、`restore-transaction`（`tx, root_generation`）、`thaw`（`tx, consistent: true`）、`root`、`ranges`（`tx, ino, page`）、`handoff`（`tx, rows, epoch`）、`report-free`、`mmap`（逐页触碰并读取 `/proc/self/pagemap` GPA）、`write`、`prepare-reuse` / `reuse` / `verify-reuse`（页复用竞态验证）。

### 6.3 全部运行时与消融环境变量开关（`IDAX_sandbox/`）

以下环境变量在启动 AgentENV `server` 前设置，由 `broker`、Firecracker 与回放器自动继承，**是开展消融实验和诊断的核心入口**：

| 环境变量 | 可选值与默认值 | 作用说明 |
| :--- | :--- | :--- |
| `IDAX_BROKER_IMPL` | `rust`（默认） / `python` | `rust` 使用 AgentENV 进程内 Rust Broker（消除 Python 进程冷启动与内存占用，仍暴露 `idax-broker.sock` 诊断监听）；`python` 回退为每沙箱拉起未修改的 `scripts/broker.py` 作同二进制 A/B 对照 |
| `IDAX_NATIVE_COMBINED_START` | `on`（默认） / `off` | `on` 使用单进程 `native-serve-hybrid --ready-fd 0` 合并初始化与服务并经 `CLOEXEC` 管道通知就绪；`off` 保留分离式 `native-init-hybrid` + `native-serve` 与 `ublk.json` 轮询 |
| `IDAX_VSOCK_RECONNECT` | `fast`（默认） / `legacy` | 捕获后重连策略：`fast` 在 Rust Broker 中使用单次 attempt 共享截止时间 + 平坦探测序列 `[15, 15, 20, 25, 35, 50, 100, 250] ms`（`python` 对照沿用 `20→250 ms`）；`legacy` 恢复 M1 的 1 s status 超时 + 50 ms 固定休眠 |
| `IDAX_RESTORE_PREFAULT_BYTES` | 页对齐整数 `0..=16777216`，默认 `131072`（128 KiB） | 子沙箱 `restore-ready` 整机同步 EPT 预填上限；`16777216` 恢复 M1，设为 `0` 全部按需缺页（仍完整恢复全部元数据） |
| `IDAX_RAM_ZEROED` | `on`（默认） / `off` | E4 消融 A：`off` 关闭显式 `ZERO` 优化，将已判定为零的候选页按普通 RAM 数据导出 |
| `IDAX_CAPTURE_HANDOFF` | `on`（默认） / `off` | `off` 关闭保存时的主动交接。按需增量共享由 `IDAX_INCREMENTAL_DAX` 单独控制，见[同构建 S、M 与 C 的设置](../../evaluation/workloads/runner/backends.py) |
| `IDAX_IMAGE_GC` | `off`（默认） / `on` | 由 `configure.py` 读取，控制 AgentENV image-cache GC（`on` 时 `interval_secs=1, min_age_secs=0`） |
| `IDAX_FORK_TIMELINE` | 绝对路径（`.jsonl`） | 可选跨进程 `CLOCK_MONOTONIC` 阶段时间线记录（未设置时不产生文件） |
| `IDAX_GC_TRACE` | 绝对路径（`.jsonl`） | 可选记录 image-cache `run_gc` 扫描耗时与保留原因计数 |
| `IDAX_REPLAY_DRAIN_HEAD` | `1` / 未设置 | 论文回放启用（`common.py`），让管道内 `head` 输出前缀后排空余量以消除 `SIGPIPE` 竞态 |
| `IDAX_SANDBOX_RUN_ROOT` | 路径 | 历史 `--mode` 入口的工作根目录。回放矩阵通过 target 的 `runtime_root` 和 `image_cache_root` 选择同一挂载点下的目录 |
| `IDAX_GUEST_REPLY_BATCH` | `on`（默认） / `off` | `guest-helper` 将 VSOCK JSON 响应序列化到有界缓冲后单次 `write_all` 发送（1,024 行从 26,632 次 `write()` 降至 1 次） |
| `IDAX_HANDOFF_BATCH` | `on`（默认） / `off` | 批量 `prepare-source-batch`、1,024 条 VSOCK `ranges` 批次与单后台线程和 guest `handoff` 重叠执行 |
| `IDAX_BUNDLE_BATCH_SYNC` | `on`（默认） / `off` | bundle 三个 JSON 文件先各自 `fsync`、按 `root/image/idax` 顺序 `rename` 后仅做单次目录 `fsync` |
| `IDAX_BROKER_READY_POLL` | `on`（默认） / `off` | broker 就绪轮询使用 `1–8 ms` 退避（`off` 回退旧 `20 ms` 固定轮询） |
| `IDAX_PRE_FREEZE_SYNC` / `IDAX_NATIVE_QUEUES` | `off` / `1`（默认） | 保留的实验参数（实测 `on` 与 `2` 队列均劣化端到端时延，默认关闭/单队列） |
| `IDAX_RETIRED_BINDINGS` / `IDAX_BINDING_DRAIN` | `on` / `on`（默认） | 释放不可达且 `refs=0` 的退役来源绑定；若存在未排空引用或 GUP pin 则保守保留 |
| `IDAX_NATIVE_GC` | `on`（默认） / `off` | 开启 AgentENV 独立后台有界 `NativeBlockGC`（与 `IDAX_IMAGE_GC` 相互独立） |
| `IDAX_NATIVE_GC_BUDGET` / `IDAX_NATIVE_GC_INTERVAL_MS` | `64` / `1000`（默认） | `NativeBlockGC` 单步最大扫描候选数 / 后台间隔 ms（生命周期事件可提前唤醒） |
| `IDAX_NATIVE_GC_TRACE` | 绝对路径（未设置） | 可选 `NativeBlockGC` JSONL 指标日志（含 `reclaimed_disk_blocks_bytes`、`already_removed`、`pinned_retired_bindings`） |
| `IDAX_COMPACT_MODE` / `IDAX_COMPACT_SELECTIVE` | `auto` / `on`（默认） | Compaction 模式（`auto`/`off`/`force`）及策略（`on`=DAX 感知选择性，`off`=全后缀消融） |
| `IDAX_COMPACT_MAX_SOURCES` / `IDAX_COMPACT_MAX_NODES` | `24` / `24`（默认，范围 `4–128`） | 活链正文来源数 / radix 节点数触发预算上限（预留发布槽位，突破 256 上限） |
| `IDAX_COMPACT_MIN_LIVENESS` / `IDAX_COMPACT_MIN_RECLAIM_BYTES` | `0.30` / `33554432`（32 MiB） | 低存活度候选判定阈值（存活率 `< 0.30` 且死空间总和 `≥ 32 MiB` 时触发选择性压缩） |

---

> **上一篇**：[01. 项目代码结构详解](01-codebase-guide.md) · **下一篇**：[03. 环境准备与完整构建指南](03-build-and-environment.md)
