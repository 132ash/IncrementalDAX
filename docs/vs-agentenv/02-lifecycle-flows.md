# 02. 全生命周期端到端流程对比：原版 AgentENV vs IncrementalDAX

> **本章目标**：把沙箱的五大核心动态操作——**① 冷启动 (`Start`)、② 只读访问 (`Read / mmap`)、③ 首次写入 (`Write`)、④ 快照与并发分叉 (`Snapshot / Fork`)、⑤ 多代整合与回收 (`Compaction & GC`)**——以清晰直观的机制示意图配合分步对照表彻底讲透，避免难以阅读的巨型纯文字框图。

---

## 2.1 冷启动流程对比（`Start`）

| 步骤 | 原版 AgentENV（`overlaybd`） | IncrementalDAX（`idax`） | 关键变化与收益 |
| :---: | :--- | :--- | :--- |
| **1. 存储准备** | 向 `uvm-ublk-daemon` 请求打开 OCI LSMT 压缩层 + 创建空白 `upper`，生成 `/dev/ublkbN` | 首次运行将 OCI 基础层**一次性物化**为 `4 KiB` 对齐只读正文与 Radix 根（缓存在 `native-cache`）；进程内 Rust Broker 单进程合并启动 `native-serve-hybrid --ready-fd 0` | 同机所有沙箱共享同一组基础只读 `inode`；消除二次 `exec` 与轮询 |
| **2. 启动 VMM** | 启动 Firecracker，仅挂普通 `GuestMemory`（2 GiB RAM）与 `virtio-blk` | 保持 `pci=off`，附加 `idax_mmio=...` 参数与独立 `64 GiB` 只读 KVM memslot；经 `SCM_RIGHTS` 绑定基础只读来源 FD | 只读共享通道与普通 RAM 彻底隔离，永不进 RAM 快照 |
| **3. Guest 初始化** | 启动内核与 `envd`，挂载 `ext4` 就绪 | 挂载 `ext4` 并在只读 tools 盘启动常驻 `guest-helper`（预打开 `/` 与 `/dev/idax-control`）；Broker 下发初始 `block-root`（**发布 `0` 条文件记录**） | **零全盘扫描**，启动耗时比原版快 **8.1%–19.1%** |

---

## 2.2 只读访问与首次写入数据流对比（`Read / mmap` & `Write`）

![只读访问路径与首次写入路径](./figures/fig2_read_write_path.png)

### 只读路径的关键步骤（左图）
1. **按需两步解析**：Guest 首次访问未修改文件区间时，经 `ext4_idax_map()` 查出逻辑块号 → 二分过滤本代覆盖表 `mutable_mask`（排除已改写区间）→ 查 `4 KiB` 不可变 Radix 树并合并相邻块（`<512 KiB` 小文件一次解完，大文件上限 `64 MiB`），缓存在 `inode` 中；
2. **安全回退边界**：本代已改写区间、`<4 KiB` 极小文件、空洞与被内核锁定的页，自动走标准 `virtio-blk` 常规页缓存；
3. **双窗口分流控元数据**：
   - 常规一次性 `read()`（`<512 KiB` 未改小文件）走**短期 `read` 窗口**直拷用户态并立刻释放，长期设备页元数据为 **`0`**；
   - 常驻 `mmap` 热文件走顶部 **`1 GiB` 紧凑窗口**按 `4 KiB` 密集打包，7 VM `struct page` 元数据从 `280 → 3.5 MiB`（**−98.75%**）；
4. **共享结果**：所有并发 VM 均直接命中宿主机只读来源文件的**同一份物理 PFN**（原版经 `O_DIRECT` 块设备各自读出 $N$ 份重复副本）。

### 首次写入路径的关键步骤（右图）
- 原版 AgentENV 直接修改 Guest 私有 Page Cache 并刷到私有 `upper`；
- IncrementalDAX 在同一文件的 XArray 中支持“只读共享范围”与“4 KiB 私有页”混存。修改 `10 MiB` 大文件中的第 `100` 页时，**只对该 1 页执行 4 步就地私有化**（分配私有页 → 切分共享范围换入 → 更新 PTE → 走标准 `ext4 → virtio-blk → 私有 upper` 落盘），其余 99.96% 的页继续跨 VM 共享，**零整文件 Copy-up** 且 100% 保留标准 `ext4` POSIX 语义。

---

## 2.3 快照与并发分叉流程对比（`Snapshot / Fork` —— 最核心对比）

![快照与并发分叉时间线对比](./figures/fig3_fork_timeline.png)

### 为什么必须重构原版 `pause_to_dir()` 的执行顺序？
- **原版 AgentENV（上图泳道一）**：一上来先**暂停父 vCPU** → 块层 `Restack` → `process_vm_readv` 把父 VM 全部脏页（包含大量未清理的旧文件页缓存）导出进增量 RAM 快照 → 恢复父 VM 与子 VM。由于先停了 vCPU，Guest 根本无法参与缓存剥离，不仅导致 RAM 快照膨胀 **3.5×**，子 VM 分叉后新读的文件仍各自制造 $N$ 份副本。
- **IncrementalDAX（上图泳道二，三阶段闭环）**：
  1. **阶段一（vCPU 运行中，Guest 可协作）**：
     - `guest-helper` 用预开 FD 执行 `FIFREEZE` 刷盘并锁定事务 ID `tx`；
     - `idax-native` 持独占 I/O 屏障**原位零拷贝封层**（保留宿主机 `inode` 与热页缓存）+ CoW 更新 Radix 索引 + 开新 `upper`；
     - Firecracker 绑定新只读 FD 并临时切窗口策略为 `eager=false`，并行预读新来源；Guest 装新根并沿活跃集合游标按 64 页批次将洁净私有页**原地替换**为共享范围（如有退役层则同步执行 `native_drain`），随后无条件恢复 `eager=true`；
     - Guest 写 `checkpoint_flush` 推进最多 16 轮 `order=9` 空闲页报告，将释放页登记进 `discarded` **候选位图**。
  2. **阶段二（vCPU 暂停静止屏障）**：
     - 暂停父 vCPU 并持设备锁置 `quiesced=true`（阻断任何异步写回）；
     - 保存设备状态（含 `Idax::State`）与 KVM 状态；
     - 在完全静止视图上通过 `pread64(/proc/self/pagemap)` 联合核验 **候选 ∧ 非脏 ∧ 非驻留/换出**，满足三条件才写入**显式 `ZERO`**（复用原版 OverlayBD `SegmentMapping.zeroed`），不确定页保守正常保存 → **RAM 增量直降 71.7%、保存提速 68.6%**。
  3. **阶段三（同盘硬链接发布 + 并行共享恢复）**：
     - 同盘 `hardlink` 克隆/发布产物并登记 `NATIVE_LEASES` 租约；
     - 恢复父 vCPU 经 VSOCK 校验 `tx` 与 `generation` 一致后 `thaw` 解冻；
     - 并行恢复 3 个子沙箱：复用轻量化 `memory ublk`、经 `SCM_RIGHTS` 绑定同一批只读 `inode`、恢复全部 hint 元数据并做有界 `128 KiB` 预填、VSOCK 校验解冻就绪（Xarray 晚期分叉反超原版 **−29.4%**）。

---

## 2.4 多代演化与后台回收流程对比（`Multi-Gen Compaction & GC`）

![传统全后缀合并撕裂共享 vs IDAX 选择性合并](./figures/fig7_selective_compact.png)

- **两层递进难题**：
  1. 仅靠可达性 GC 会被旧层里残留的几个 `16 KiB` 小文件或旧引用永久钉死（12 代仅回收 `1.34 MiB`），且超长链撞上 256 槽位硬上限；
  2. 直接照搬传统块存储的**全后缀合并（左图）**会连同高存活热层（`Slot 1, inode #101`）一起重写成新文件（`inode #205`），导致老兄弟 A 与新兄弟 B 指向两份不同物理页，宿主机瞬间多出 **`+64 MiB`** 热页重复、搬运 **`128.5 MiB`**。
- **IncrementalDAX 闭环（右图）**：
  1. Checkpoint 时 $O(1)$ 检查版本根各层存活率与槽位计数，满足低存活率（`<30%` 且死空间 `≥32 MiB`）或槽位预算（`≥24`）时触发合并；
  2. 永远保护基础层 `Slot 0`，**跳过高存活热层 `Slot 1`**（老/新兄弟继续共享同一个 `inode #101`，**热页重复 = 0**），只把碎片层（`Slot 2/3`）里的 `0.09 MiB` 有效页搬迁到极小新层；
  3. 冻结态 Guest 执行 `native_drain` 撤除对已退役层的只读引用（保守跳过脏页与真实 GUP pin），Broker 释放 `refs==0` 的 Firecracker 绑定，后台有界 `NativeBlockGC`（单步 `0.61 ms`）安全删旧文件 → **12 代磁盘 −83.0%、共享页 −77.9%、300 代活跃来源峰值仅 23 层**。

---

> **上一篇**：[01. 自顶向下全栈架构对比](./01-architecture-diff.md) · **下一篇**：[03. 四大主要核心机制详解（论文 §3 System Design 主体）](./03-primary-mechanisms.md)
