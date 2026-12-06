# IDAX 移植到 AgentENV / Firecracker：Milestone 1 反馈报告

本文保留 M1 当时的实测结论。当前版本已完成 [M1.5 fork 优化](../improvements/M1.5_fork/experiment/report.md)；旧结果另存于 [M1 基线目录](../improvements/M1.5_fork/experiment/results/m1-baseline/)，`results/` 保存最新回归。

实验日期：2026-12-06，北京时间。P0–P4 已通过，新增源码、集成补丁、脚本、文档和实验结果均在 `IDAX_sandbox/`；原 `idaxfs/`、`baselines/AgentENV/` 工作树未被本次移植覆盖。

**主要结果：**四个子沙箱共享新增 32 MiB 文件的全部 8192 个宿主页，快照独立恢复、二次快照、暂停恢复和三个失败边界均通过。Xarray 四沙箱任务中，IDAX 的物理 PFN 并集采样最大值中位数降低 **37.4%**，文件缓存并集降低 **67.6%**，cgroup 峰值降低 **33.5%**。代价是三子沙箱 fork 就绪明显变慢：early/late 为基线的 **2.66× / 3.41×**。工具 CPU 基本不变；不能将本轮结果描述为全面提速。

## 1. 架构落点与关键决策

用户根文件系统 `/dev/vdb` 采用 native upper、4 KiB radix 索引、不可变来源 FD 和页交接；匿名内存、内核状态及未交接页继续使用 AgentENV 的增量 RAM LSMT、memory ublk 和 Firecracker File backend。外部 `SandboxBackend` 方法、aenv CLI、HTTP 接口不变，内部通过 `firecracker.storage_mode = "overlaybd" | "idax"` 切换。

设备选用 **Platform-MMIO + 独立只读 GPA aperture**。原 PCI 管理器对自定义非 virtio 设备、128 KiB 控制 BAR/64-bit 数据 BAR、现有 MSI/INTx 和自定义设备快照状态的集成未同时具备直接复用条件，四项核对见[设备路线](device-route.md)。两侧都保留 `pci=off`、使用 virtio-MMIO。IDAX 控制区为 128 KiB，数据 aperture 为 64 GiB，顶部 1 GiB 是紧凑 mmap 窗口；只消耗一个固定只读 KVM memslot，不进入普通 GuestMemory、DMA 或 RAM 导出。

| 基线 | 实际使用版本 |
| --- | --- |
| AgentENV | `29360d3d8bbecaef69ace0d0077cb59b94fb0f15`，保留当前本地存储改动 |
| Firecracker | `90288c397d6d3fa576f9d367d997bdeebf835f10`，`1.15.1-patch-v1`，musl release，seccomp 开启 |
| Linux 源码 | `4a2b0ed2ac7abe9743e1559d212075a0ebac96b3` 及当前 IDAX/KVM 本地补丁 |
| Guest | 两侧同一 `6.19.9-idax-firecracker-dirty` |
| 被测 VMM 的 Host | 专用嵌套 KVM host，`6.19.9-idax-firecracker-host-dirty` |
| 物理 Host | `6.19.9+`，实测未实现 `KVM_IDAX_SOURCE` |
| tools / Rust | `0.1.0-idax.5` / `1.94.0` |

物理宿主机没有该 KVM 扩展，故使用 QEMU 启动一台带补丁的专用宿主机，**所有被测沙箱仍是 Firecracker**。P1/P2/P3 的 source-hints 均在该环境实际启用，未拿 unpatched 开发模式代替正式验收。完整版本记录见 [versions.json](../improvements/M1.5_fork/experiment/results/m1-baseline/versions.json)；初始工作树记录中的 Firecracker 分支头与最终选定的 v1 提交有所不同，最终测试以这里列出的固定提交为准。

### 捕获和显式 ZERO

公共捕获顺序为：helper 冻结 ext4 → native 独占屏障排空 I/O、封层、换 upper、发布根 → 注册 FD/关联新根 → source-only + lazy-window 页交接 → free-page reporting → 暂停 vCPU/设备修改 → 保存设备/KVM 状态 → 导出普通 RAM。snapshot/fork 随后恢复父 VM 并显式解冻；pause 保留暂停状态。helper 预打开所需 FD，程序位于只读 tools 盘、状态在 tmpfs；断线/超时使事务失效，不自动解冻。

丢弃历史只生成候选位图。最终静止视图上，合并 KVM dirty 和 VMM 软件 dirty，并检查 pagemap present/swapped，只有仍能证明已丢弃的页才写显式 ZERO。无法证明的页正常保存。复用 OverlayBD 现有 `zeroed` mapping，HOLE 仍继承父层；GPA 按各 RAM region 累计长度换算 image_offset，aperture 不计入。

最新 P3 实测生成 **84,671 个 ZERO 页**，**10,049 页跳过写零、正常保存**。在报告之后、暂停之前重新分配并写入 32 MiB 匿名区，证明其中 **2,608 页曾被报告丢弃后复用**，恢复后整个区域的字节保持正确。独立内存测试另覆盖未进入软件 dirty bitmap 的写入和非连续 GPA 区域。

### Repository 与来源寿命

本机 repository 发布/解析保留 native 根、正文、radix 节点和旧 token 引用的 binding。恢复分支为这些来源建立自己的 hardlink，保持 device/inode；RuntimeArtifactSet 对所有引用来源持有 FD 租约。父沙箱删除后，子沙箱和保留快照仍可使用来源。发布代码不走 OverlayBD 的 copy fallback；分支 hardlink 路径实测跨文件系统返回 **EXDEV**，没有复制或发布产物，见 [source-identity.json](../improvements/M1.5_fork/experiment/results/m1-baseline/source-identity.json)。

主要代码位置见[架构与源码索引](architecture.md)：Firecracker 在 `src/firecracker/`，guest 适配/helper 在 `src/guest-platform.inc`、`src/guest-helper/`，native 复用/基础镜像物化在 `src/storage/`，AgentENV/repository 在 `src/agentenv/idax.rs` 和 `scripts/apply-agentenv.py`、`scripts/agentenv_p3.py`，每沙箱控制器在 `scripts/broker.py`。未移植 sidecar、direct-PFN、singleflight，也未扩展 pool、DAMON、跨节点或附加盘。

## 2. P0–P3 铁证

| 验收项 | 结果与证据 |
| --- | --- |
| P0：6.19.9、tools/init/pivot_root、OverlayBD start/exec/snapshot/fork/stop | PASS；O_DIRECT 配置下也已回归，[P0](../results/p0-lab.json) |
| P1：双 VM 非零 mmap 完整链路与写隔离 | PASS；256 页/1 MiB，source-hints=true、单 memslot，[P1](../results/p1-lab.json) |
| P2：标准 CLI、基础页共享、upload/download 与清理 | PASS；两个沙箱共享 `/usr/lib/libcrypto.so.3` 的 1218 个完整页，1 MiB 传输直接字节相等，[P2](../results/p2-lab.json) |
| P3-1：直接 fork 四子、32 MiB 新增文件 | PASS；全部 8192 页来自本次新封层并共享同一 host PFN，各自写入互不污染 |
| P3-2：snapshot → 删父 → start snapshot | PASS；独立父实例生成文件并发布，删除父后独立恢复、写入、再次 snapshot |
| P3-3：pause → stop → build_from_paused_state | PASS；旧 FC PID 消失，恢复后可继续 exec |
| P3-4：报告后匿名页复用 | PASS；32 MiB 字节完整、2608 页有明确复用证据 |
| 封层、切根后、RAM 导出三个故障边界 | PASS；均返回 Terminal、停止 VM、不发布半成品 |
| 来源同盘/跨盘约束 | PASS；hardlink 保持 inode，删父可读，EXDEV 无复制 |
| 清理 | PASS；验收创建的 FC/native/broker 进程、ublk 和 native 来源 FD 无残留 |
| Git 内容检查 | PASS；`check_git_contents.py --all-history` 检查 54 个现有提交、0 违规；新增未提交交付文件另行检查不超过 1 MiB |

P3 摘要见 [p3-lab.json](../improvements/M1.5_fork/experiment/results/m1-baseline/p3-lab.json)。完整文件偏移→guest PTE/GPA→VMM HVA→host PFN 坐标保存在 [evidence/](../improvements/M1.5_fork/experiment/results/m1-baseline/evidence/index.json)，四个子分支各有 8192 行 CSV；不是用 read 的匿名副本 PFN、RSS 或 KSM 推测共享。大体积逐页 JSON、串口日志等原件保留在摘要指向的 `results/runs/`。

## 3. 真实任务公平对照

Xarray #6992，基线 `45c0a114e2b7b27b83c9618bc05b36afac82183c`，复用仓库冻结的真实 DeepSeek 工具轨迹。主干加三条 early、三条 late 分支，最多四沙箱并发，包含中途 repository snapshot 和第二次 fork。每组 104 条命令，共四组、416 条；本轮未调用在线模型。

统一条件：物理核 cpufreq min=max **2 GHz**，KSM=off；Firecracker/ublk pool=off，DAMON=off，GC=off；同一 6.19.9 kernel/VMM/tools，virtio-MMIO、2 vCPU/2 GiB 每沙箱；dirty tracking/reporting=on，压缩=off；正文 O_DIRECT，metadata buffered，两侧使用 volatile-cache/FLUSH 持久写语义。实际存储进程正文 FD 的 O_DIRECT flags 在全部观测点通过核对。native 的跨队列 FLUSH/FUA 排空及重新打开恢复测试也通过。

基础镜像先分别准备一次，冷启动计时不含下载/转换；每组前清空专用 L1 宿主机缓存。顺序严格为 R1 OverlayBD→IDAX、R2 IDAX→OverlayBD。实验后原 CPU/KSM 设置已恢复，见 [benchmark-host.json](../improvements/M1.5_fork/experiment/results/m1-baseline/benchmark-host.json)。

| 指标 | OverlayBD R1 / R2 / 中位数 | IDAX R1 / R2 / 中位数 | 中位数变化 |
| --- | ---: | ---: | ---: |
| 冷启动 start (ms) | 3522.19 / 2466.21 / 2994.20 | 2656.00 / 2619.01 / 2637.51 | -11.9% |
| snapshot 总耗时 (ms) | 1886.77 / 1862.02 / 1874.40 | 1209.73 / 1096.98 / 1153.36 | -38.5% |
| snapshot：pause (ms) | 0.35 / 0.35 / 0.35 | 0.27 / 0.29 / 0.28 | -19.1% |
| snapshot：准备，含冻结/切根/交接/report (ms) | 0.12 / 0.13 / 0.12 | 289.98 / 104.96 / 197.47 | — |
| snapshot：其中页交接 (ms) | 0.00 / 0.00 / 0.00 | 243.50 / 69.76 / 156.63 | — |
| snapshot：save (ms) | 544.67 / 540.45 / 542.56 | 252.12 / 266.02 / 259.07 | -52.3% |
| snapshot：GC，关闭 (ms) | 0 / 0 / 0 | 0 / 0 / 0 | — |
| early fork 三子就绪 (ms) | 783.01 / 878.56 / 830.78 | 2210.67 / 2215.86 / 2213.26 | +166.4% |
| late fork 三子就绪 (ms) | 862.26 / 788.53 / 825.39 | 2778.09 / 2853.01 / 2815.55 | +241.1% |
| 物理 PFN 并集，采样最大值 (MiB) | 5072.82 / 5010.85 / 5041.84 | 3075.70 / 3232.02 / 3153.86 | -37.4% |
| 文件缓存 PFN 并集，采样最大值 (MiB) | 1079.61 / 1086.90 / 1083.25 | 350.94 / 350.43 / 350.68 | -67.6% |
| cgroup memory.peak (MiB) | 5980.45 / 5982.01 / 5981.23 | 3861.21 / 4093.12 / 3977.17 | -33.5% |
| 工具累计墙钟 (s) | 232.69 / 229.68 / 231.19 | 227.21 / 228.87 / 228.04 | -1.4% |
| 工具 CPU (s) | 231.76 / 233.17 / 232.47 | 232.94 / 234.04 / 233.49 | +0.4% |

IDAX 中途 snapshot 的 freeze 为 31.49/20.07 ms，seal/root 为 7.96/8.46 ms。交接是新增成本，save 成本降低；两侧准备步骤不同，因此不把接近零的基线准备时间换算成夸大的百分比。

![阶段内存观测](../improvements/M1.5_fork/experiment/results/m1-baseline/memory-stages.svg)

这里的 PFN 属于 **Firecracker 所在 L1 宿主机**，覆盖该组服务进程及相关驻留 backing，按 PFN 去重，不是物理机整机 RSS，也不包含宿主全部 slab/EPT。五个阶段的最大值不等于全程峰值；连续 cgroup peak 单列。文件缓存包括普通 guest 文件页和 host 来源正文，重叠页只计一次。fork 时间包含捕获、父恢复和三个子 VM 全部就绪，不是单个 VM 的纯 restore。测量实现、边界和缓存条件见[测量口径](measurement.md)。

机器可读结果为 [comparison.json](../improvements/M1.5_fork/experiment/results/m1-baseline/comparison.json)、[p4-lab.json](../improvements/M1.5_fork/experiment/results/m1-baseline/p4-lab.json)；原始四组日志及每条工具输出位于 `results/runs/lab-20261206-082134/results/runs/p4-20261206-082152/`。仅两个样本，不作显著性推断；冷启动两轮排序并不一致，不能据中位数宣称稳定启动加速。

## 4. Agent 产出和清理

七条分支最终补丁在四组之间**直接字节相等**；104 条命令的退出状态向量完全一致；22 个 pytest 输出路径中的 passed/failed/deselected 等计数也一致。每组有 26 条非零退出命令，既包含环境调查、预期复现和 SIGPIPE，也包含候选修复尚未通过的测试。没有为获得通过结果修改冻结轨迹。

| 分支 | 代表性末段 pytest 结果（四组一致） |
| --- | --- |
| backbone | `backbone_finish/002`：2 failed、2 passed；reset_index/drop 候选修复仍不完整 |
| early_1 | `early_1_finish/007`：7 passed |
| early_2 | `early_2_finish/007`：2 passed |
| early_3 | `early_3_finish/007`：2 passed |
| late_1 | `late_1_finish/005`：1 failed、3 passed |
| late_2 | `late_2_finish/006`：25 passed |
| late_3 | `late_3_finish/004`：4 passed |

因此 P4 PASS 表示沙箱生命周期、数据和受控轨迹一致性通过，**不表示所有 Agent 候选都解决了 Xarray 问题**。可直接查看 [task-output/](../results/task-output/)、[pytest 摘要](../improvements/M1.5_fork/experiment/results/m1-baseline/task-tests.json)、[任务记录](../improvements/M1.5_fork/experiment/results/m1-baseline/workload.json)，完整 stdout/stderr 保留在每分支 `results.tar`。

每组删除所有 VM 后，FC/native/broker 进程、ublk 和服务 native FD 差集为空；停止服务后专用 cgroup 的进程列表为空，再删除 cgroup。外层实验 VM 自动关机，临时 scratch/qcow2 删除，CPU/KSM 配置恢复。运行跨度是受控多阶段任务回放，不外推为数小时在线 Agent 会话的稳定性证明。

## 5. 新现象与 M2 建议

1. **当前主要短板在 fork 捕获之后。** early capture 中位数约 0.508 s，基线约 0.477 s；late capture 约 0.300 s，反而低于基线约 0.550 s。但扣除 capture 后的 fork 剩余时间，IDAX early/late 约 1.705/2.515 s，基线约 0.354/0.275 s。由这些计时可定位到父恢复/子 native 启动、FD/窗口恢复及 helper/envd 就绪这一段；尚不能归因到其中某一个步骤。M2 应先细分该段，再决定是否引入能力分组的 pool。
2. **Linux 6.19 的状态恢复要求不同。** 原 Firecracker MSR 保存白名单遗漏 IA32_XSS/XFD，恢复时出现 XRSTORS #GP；已补齐并回归。Platform GSI 也必须转换为实际 Linux IRQ，不能把 GSI 5 直接当 IRQ 5。
3. **保存 VSOCK 会重置连接。** 捕获后父 VM 和恢复子 VM 都需重连 helper，再确认事务/根后解冻。不能依赖旧 socket，也不能用自动解冻掩盖超时。
4. **download/sendfile 会影响共享状态。** 开发诊断中，下载后同一文件的 mmap 可落回普通 RAM，立即交接仅恢复部分页，符合被 pin 的页应跳过的契约。本轮从独立父实例分别测 repository 与直接 fork，性能回放把下载放在分支最后一次观测之后；这些边界不能忽略或宣称任何访问方式都始终零副本。
5. **内存收益已成立，吞吐收益很小。** 文件缓存物理并集显著下降，CPU/累计工具墙钟基本不变；只有一个真实任务、两轮样本。M2 可增加另一个既有任务和更长会话，并在保持本轮控制变量的基础上评估恢复阶段成本、pin 跳过情况及进程元数据开销。

跨节点来源重绑定、服务重启后的全局租约恢复、附加盘、pool/DAMON、PVM/aarch64 和旧格式双向兼容仍按计划留在 M2。构建与复现入口见[运行说明](runbook.md)。
