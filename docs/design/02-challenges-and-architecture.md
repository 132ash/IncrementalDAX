# 第 2 章：核心挑战与系统整体架构（Challenges & Architecture）

> **一句话理解本章**：让普通可读写的 `ext4` 文件系统在多次 checkpoint 和多路分支之间持续共享宿主机只读物理页，既不能牺牲 POSIX 兼容性，也不能引入启动扫描、元数据膨胀或写污染。本章先提炼五大核心技术挑战，再给出 IDAX 的四大设计原则、六层组件架构、三级地址映射，以及从 Git 提交历史梳理出的架构演进脉络。

---

## 2.1 五大核心系统挑战

要将第 1 章的“checkpoint 封层共享”洞见落地为真实可用的虚拟化存储系统，必须同时正面解决五个紧密耦合的系统难题：

### 挑战一：完整 POSIX 文件语义与细粒度跨 VM 页共享如何兼得？
Agent 沙箱运行任意真实工程工具（`git`、`pytest`、`jest`、编译器、包管理器），高度依赖硬链接、原子 `rename`、`truncate`、稀疏空洞、文件锁与日志崩溃恢复。
- 如果像静态只读镜像一样自研只读文件系统再套一层 OverlayFS，不仅元数据管理复杂，而且每次修改一个小字节就会触发整文件 copy-up，破坏大文件的局部共享，也难以在运行中平滑封层。
- 反之，如果完全沿用标准 `ext4`，`ext4` 原生只认块设备和私有页缓存，根本不知道哪些数据块属于跨 VM 不可变来源。

### 挑战二：海量小文件下的“启动发现成本”与“内核元数据倒挂”
真实代码仓库与 Python/Node 依赖环境动辄包含数万到数十万个几 KiB 至几百 KiB 的小文件，而单次 Agent rollout 只访问其中一小部分：
1. **启动发现爆炸**：如果在启动/恢复时把镜像内所有可共享文件的路径与偏移全量推送给 guest，启动时延与常驻内存会随镜像规模线性膨胀。
2. **`struct page` 元数据爆炸**：Linux 内核按 **`2 MiB`** 小节（section）为设备内存登记 `struct page`（每 `4 KiB` 占 `64 B`，即每 `2 MiB` 小节固定消耗 **`32 KiB`** 元数据）。如果沙箱分散读取或 `mmap` 分布在不同 2 MiB 区间的小文件，每台 VM 仅 `struct page` 就会吃掉数十 MiB，7 台 VM 合计高达 **`280 MiB`**，甚至出现“元数据开销反超省下的文件缓存”的倒挂现象。

### 挑战三：多代 Checkpoint 的零拷贝封层、低停顿交接与分支写隔离
当父沙箱在运行中写入新文件并执行 checkpoint/fork 时：
- **不能复制正文或重建全盘索引**：否则封层耗时将随镜像体积恶化；
- **不能全盘扫描历史文件寻找待交接页**：否则 checkpoint 停顿随历史文件总数线性增长；
- **不能破坏写隔离与特殊页语义**：任意子沙箱首次改写某一共享页时必须立刻私有化，且交接过程必须严格绕开正在做 DMA 的 pinned 页、`mlock` 页以及 `MAP_PRIVATE` 匿名副本。

### 挑战四：释放的 Guest RAM 如何在增量内存快照中安全回收？
把父沙箱的新增洁净文件页交接为只读来源映射后，如果旧的 guest 物理页不真正归还宿主机，物理内存并不会减少；而如果直接通过 `free_page_reporting` 报告释放，还会遇到两类严峻的正确性问题：
1. **页复用竞态**：`fsfreeze` 只冻结文件系统写入，不阻止 guest 匿名内存或内核在“空闲页报告完成”到“vCPU 暂停”之间的微小窗口里重新分配并写入刚报告过的页；若盲目将其记为零页，恢复后会导致静默数据损坏。
2. **增量 RAM 快照中 `ZERO` 与 `HOLE` 的语义差异**：在 AgentENV/Firecracker 的多层增量内存快照（LSMT）中，省略范围（`HOLE`）表示“继承父层旧数据”，而交接释放的页必须写成显式零覆盖（`ZERO`），才能防止子沙箱恢复时把父层旧文件缓存重新读回来。

### 挑战五：高密度并发下的时延平衡（恢复风暴、预填阻塞与锁争用）
跨 VM 共享把数据路径从 guest 私有页缓存转移到了 KVM EPT 与宿主机只读页缓存：
- 恢复后若全部按需缺页，会引发冷启动 EPT 缺页风暴；若在保存/恢复阶段无界同步预填 EPT，又会严重拖慢 checkpoint 交接与 fork 就绪时延；
- 当多个并发 VM 首次同时触达同一只读来源时，宿主机侧 `filemap` 加入 folio 与 VMM 窗口预填很容易成为新的 CPU 与尾延迟热点。

---

## 2.2 四大核心设计原则

针对上述五大挑战，IDAX 确立了四条简洁而贯彻全栈的设计原则：

1. **语义归 `ext4`，共享归 IDAX**：目录树、路径解析、inode 生命周期、权限、块分配与 JBD2 日志恢复完全交给 guest 内的成熟 `ext4`；IDAX 只在 `address_space` 页缓存与块地址翻译层切入共享。
2. **索引按需解析，启动零预扫**：沙箱启动或恢复时发布的共享文件记录数为 **`0`**，仅关联当前版本的 `4 KiB` 只读 radix 块索引根与来源表；只有文件被真正访问时才按需翻译并缓存。
3. **读写分流与页级混合共存**：同一文件的页缓存同时容纳普通私有 folio 与不可变共享范围；小文件 `read` 走零长期元数据的短期窗口，`mmap` 走顶部 `1 GiB` 紧凑窗口；首次修改任何共享页即原地私有化为普通 `4 KiB` folio。
4. **原位封层与生命周期感知的协同准备**：checkpoint 原位封存私有 data 文件（零正文拷贝、保留宿主 inode 与热页缓存）并以 CoW 路径复制更新索引；仅在分支保存点按当前集合游标做驻留页交接与空闲页回收；运行期、交接期、恢复期分别采用差异化的 EPT 预填与来源预读策略。

---

## 2.3 系统整体架构与六层组件

IDAX 在架构上划分为职责清晰的六层组件，这一抽象同时统一覆盖了 **独立文件系统原型（`idaxfs`，基于 QEMU/PCI）** 与 **生产沙箱移植版（`IDAX_sandbox`，基于 AgentENV/Firecracker Platform-MMIO）**：

```mermaid
flowchart TB
  subgraph Control["⑥ 控制面编排层"]
    CTRL["idaxfs: Python 控制器 (native_catalog / BlockGC)<br/>IDAX_sandbox: AgentENV Server + 每沙箱 IDAX Broker"]
  end

  subgraph Guest["①② Guest 沙箱 VM (Linux 6.19.9)"]
    APP["Agent 应用与工具进程 (read / mmap / write)"]
    EXT4["① 文件系统层：Guest ext4 (路径 / inode / 块布局 / 日志)"]
    CACHE["② 客户机缓存与驱动层：混合页缓存 + IDAX Guest 驱动<br/>(按需查树 / 短期 read 窗口 / 1 GiB 紧凑 mmap 窗口 / 写时私有化 / 页交接)"]
    HELPER["Guest Helper (IDAX_sandbox 经 VSOCK 承载 freeze / root / handoff / report)"]
    APP --> EXT4
    APP --> CACHE
    EXT4 <--> CACHE
  end

  subgraph VMM["③④ 虚拟化与宿主内存层"]
    DEV["③ VMM IDAX 设备<br/>(QEMU PCI BAR0+BAR2 / Firecracker Platform-MMIO + 单只读 memslot)"]
    KVM["④ Host KVM 扩展 (kvm-source-mapping)<br/>(只读 EPT / 邻页预映射 / 有界保留提示 / 恢复预填)"]
    DEV <--> KVM
  end

  subgraph Storage["⑤ 宿主存储服务与共享物理页"]
    NATIVE["⑤ 每沙箱 IDAX Native 存储服务 (Rust + ublk)<br/>(OverlayBD 私有 upper / O_DIRECT 正文 / FLUSH-FUA 独占屏障 / 原位封层 / Radix 索引)"]
    HOSTPC["宿主机文件系统与共享只读物理页缓存<br/>(基础镜像 + 各代原位封存的不可变只读来源文件，保留 dev/ino)"]
    NATIVE --> HOSTPC
  end

  CTRL -- "block-root / checkpoint / 策略切换" --> NATIVE
  CTRL -- "QMP / Unix SCM_RIGHTS (只读来源 FD)" --> DEV
  CTRL -. "VSOCK / 串口控制" .-> HELPER
  HELPER --> CACHE
  EXT4 -- "私有写入与回退读 (virtio-blk → ublk)" --> NATIVE
  CACHE -- "共享只读访问 (DAX Aperture / 窗口)" --> DEV
  KVM -- "只读文件页直接映射 (共享 Host PFN)" --> HOSTPC
```

各层职责边界如下：

| 层级 | 组件 | 核心职责 |
| :--- | :--- | :--- |
| **① 文件系统层** | Guest `ext4` | 目录树、路径解析、inode 代次管理、逻辑块分配、权限检查与 JBD2 崩溃恢复 |
| **② 客户机缓存与驱动层** | 混合页缓存 + IDAX Guest 驱动 | 维护同一 inode 下的共享范围与普通 folio、按需遍历 radix 索引、管理短期/紧凑窗口、写时私有化、当前集合游标交接与空闲页报告 |
| **③ 设备模拟层** | QEMU PCI 设备 / Firecracker Platform-MMIO 设备 | 维护只读来源 FD、固定只读 GPA aperture、binding/generation/token 校验、窗口映射、来源预读与有界恢复预填 |
| **④ 虚拟化内存层** | Host KVM 扩展（`KVM_IDAX_SOURCE`） | 在只读 KVM memslot 上处理来源缺页、建立只读 EPT、基于邻页和保留提示做自适应预映射 |
| **⑤ 数据存储层** | 每沙箱 Rust Native 存储服务（`idax-overlaybd` / `idax-native`） | 提供 `ublk` 私有写层、正文 `O_DIRECT`、读写/持久化屏障、原位封层、CoW 4 KiB radix 索引发布 |
| **⑥ 控制面编排层** | Python 控制器 / AgentENV + Broker | 编排沙箱生命周期、协调冻结/封层/交接/快照/恢复事务、管理来源硬链接与 FD 租约、执行版本回收 |

---

## 2.4 核心抽象：三级解耦地址映射

理解 IDAX 最直观的方式，是追踪“应用读取文件偏移 `off` 的一个 `4 KiB` 页，如何最终落到宿主机上跨 VM 共享的只读物理页帧（PFN）”：

```text
应用请求 (inode, file_offset)
   │
   ▼  【第一级映射】Guest ext4 (ext4_idax_map)
(inode_generation, file_offset) ──▶ logical_disk_block
   │  * 复用 ext4 语义；truncate / 删除重建会递增 inode_generation，自动失效旧缓存
   ▼  【第二级映射】不可变 4 KiB Radix 共享块索引 (block_lookup，512 路扇出)
logical_disk_block ──▶ (source_slot ∈ [0,255], sealed_file_offset)
   │  * 随 checkpoint 经 CoW 路径复制增量演进；未修改子树跨版本零拷贝复用
   │  * 通过 mutable_mask 屏蔽当前未封层的可写覆盖区间
   ▼  【第三级映射】Guest IDAX 驱动 + VMM 设备 + Host KVM
(binding, generation, aperture_offset / compact_alias) ──▶ Host RO Source FD → Host PFN
   │  * 多个 VM 的 EPT 共同指向宿主机页缓存中的同一物理页帧 (Host PFN)
   │  * 任一 VM 首次写入即在页缓存层拆分共享范围并分配私有 4 KiB folio，绝不修改只读来源
```

这三级解耦使得系统的三个维度完全正交：
- **文件语义演进**（改名、截断、删除）只影响第一级；
- **多代快照版本演进**（封层、派生、回收）只影响第二级；
- **虚拟化地址空间与内存优化**（紧凑窗口、短期窗口、EPT 预填、PCI/Platform-MMIO 适配）只影响第三级。

---

## 2.5 从 Git 提交历史看架构演进脉络

回顾整个仓库从早期原型到最新论文评估的提交历史，可以清晰看到 IDAX 是如何一步步通过真实瓶颈驱动、不断简化并收口架构的：

| 演进阶段 | 代表提交与范围 | 解决的核心问题与关键转折 |
| :--- | :--- | :--- |
| **Phase A1–A8**：用户态共享层目录 | `d76b91d1` → `86427393` | 建立不可变层目录、持久化页索引、OverlayBD 对齐页适配、页级可写层、可恢复封层发布、零拷贝视图分支与带租约的 GC。 |
| **Phase A9–A13**：Guest DAX 驱动与混合映射 | `fd521fa2` → `1b53b725` | 引入 QEMU PCI `incremental-dax` 设备与 Guest 驱动；依次打通只读分层 DAX（A9）、挂载后页级私有写（A10）、混合 mmap 一致性（A11）、原位 checkpoint（A12）和有界后台准备（A13），修复 KCSAN 竞争。 |
| **Phase A14 & P17–P20**：驻留写缓存与流水线 | `90c29f70` → `2147d1dc` | 引入全页 OverlayBD epoch、驻留写回与批量 DAX 交接；探索设备页跨 checkpoint 保留、流水线化发布、共享不可变索引与惰性 mmap 切换。 |
| **Native 架构重构**：`ext4` 原生混合页缓存 | `8aafdcb5` → `dfb6df67` | **关键架构转折**：收口为 Guest `ext4` 直接挂接 Native 混合页缓存 + OverlayBD 原生 `ublk` 私有写层；补齐 4 KiB 按需 radix 块索引、1 GiB 紧凑 mmap 窗口、小文件短期 read 窗口、当前集合游标、64 页批次交接、有界 `BlockGC` 与 `2 MiB` 恢复预映射，完成 **18 场景完整矩阵（2026-12-02）**。 |
| **Round 2 & Round 3**：交接期根因剖面与定点降耗 | `dea72df4` → `9f242d4c` | 基于统一 `CLOCK_MONOTONIC` 与 perf 剖面定位 Xarray/BPO 交接瓶颈：Round 2 加入 `handoff_source_only`（交接 −10.42%）；Round 3 加入局部窗口策略 `handoff_lazy_windows`（交接 **98.08 → 26.39 ms，−73.09%**），并基于实测否决了“全局按需 EPT”与“提前填充来源 PTE”两项退化候选。 |
| **Milestone 1（M1）**：移植至 AgentENV / Firecracker | `9f242d4c` | 保持外部 `SandboxBackend` / `aenv` CLI / HTTP API 不变，独立工作区 `IDAX_sandbox/` 完成 Platform-MMIO 设备、单只读 memslot + `SCM_RIGHTS`、常驻 VSOCK Guest Helper、公共 `pause_to_dir` 捕获重构、无竞态显式 ZERO RAM 导出与同盘 hardlink Repository，通过 P0–P4 全部铁证。 |
| **Milestone 1.5（M1.5）**：Fork 时延根因修复 | `dd92ea92` | 针对 M1 三子 fork 偏慢问题，用跨进程时间线定位两大根因（VSOCK reset 后 1 秒超时竞态 + 16 MiB 同步预填长尾），通过 `IDAX_VSOCK_RECONNECT=fast` 与 `128 KiB` 恢复预填预算将 early/late fork 分别缩短 **50.2% / 76.6%**。 |
| **Paper Evaluation（E1–E4）**：论文级系统评估 | `bb6ce1e5` | 在同栈 Firecracker/6.19.9 上完成 E1（三仓库主矩阵）、E2（1/4/7 并发扩展）、E3（6 代演化与 GC）、E4（`zeroed` / `handoff` 消融）共 **40 组有效实验**，产出完整图表、PFN 证据与透明边界清单。 |
| **`fork_compact` 闭环优化**：Early Fork、Native BlockGC 与选择性 Compaction | `b1fe442d`（tools `0.1.0-idax.10`） | ① 定位并消除 guest helper VSOCK 26,632 次碎片写并实现来源准备批量并行，Xarray `early fork` 压至 `859.7 ms`（仅 `+10.1%`），无前置 snapshot 的独立 `late fork` 反超基线 `−10.3%`；② 补齐 Firecracker/AgentENV 侧有界 `NativeBlockGC`、Guest 退役绑定清理（`native_drain.inc`）与 DAX 感知选择性后缀 Compaction（`shared_compact.rs`），破解小残余钉死整块（12 代 native 磁盘 `−83.0%`、正文 PFN `−77.9%`），300 代压测突破 256 槽位硬上限，并量化选择性合并较全后缀合并消除 `64 MiB` 热页重复与 `1427×` 写放大。 |
| **`rust_broker` 零冷启动与 VSOCK 共享预算**：进程内 Rust Broker + 合并启动 | 当前分支最新提交 | ① 将每沙箱 `python3 scripts/broker.py` 下沉为 AgentENV 进程内 Rust 模块（`broker.rs`/`broker_io.rs`/`broker_capture.rs`，保留 `IDAX_BROKER_IMPL=python` 对照），叠加 `idax-native native-serve-hybrid --ready-fd` 单进程管道就绪，彻底消除 4 并发 Python 进程与 ~102–130 ms 冷启动（broker 内部启动降至 `29–36 ms`）；② 消除 `fast` VSOCK 重连的双重满额超时与 180 ms 指数悬崖（单次 attempt 共享截止时间 + 平坦探测序列），使 Xarray `early fork` 追平反超 OverlayBD（`820.3 vs 820.6 ms`、`793.2 vs 804.2 ms`）、Sphinx `late fork` 反超 OverlayBD（`477.1 vs 482.3 ms`）、Sphinx/Prettier `early` 差距缩至仅 `+13.9%–14.8%`，并同步净降多组总 PFN 与 `cgroup peak`。 |

这一演进轨迹体现了一个重要工程规律：**架构从“重型自定义视图”不断收敛为“最小侵入 `ext4` + 按需索引 + 生命周期感知的窗口/预填策略”，并最终以零外部 API 变更的方式完整融入生产级微虚拟机沙箱框架。**

---

> **上一篇**：[第 1 章：研究背景与动机](01-motivation.md) · **下一篇**：[第 3 章：主要技术点与具体设计](03-core-mechanisms.md)
