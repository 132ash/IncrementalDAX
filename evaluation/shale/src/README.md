# Shale 对照实现

本批次使用独立实现。现有源码树和[论文](https://arxiv.org/pdf/2612.20824)未提供可核验的作者实现及配套内核补丁，宿主使用现有 KVM。请将以下表格中的论文机制与后面的原型实现分开解读。

## 机制重合度

| 阶段 | Shale-blk | Shale-Seal | IDAX |
| --- | --- | --- | --- |
| 读取 | [VMM 共享组合索引、virtio-blk 和 OverlayBD 写层](https://arxiv.org/pdf/2612.20824#page=9)。块请求把数据交给 guest 缓冲区 | [virtio-pmem 与 FS-DAX](https://arxiv.org/pdf/2612.20824#page=5) 将只读层直接映射给 guest | guest ext4 按文件区间解析来源，同一 inode 的共享区间与普通私有页可以共存 |
| 写入 | 通过块请求更新独立写层 | [KVM 按来源路由 EPT](https://arxiv.org/pdf/2612.20824#page=6)。首次写已有非零 lower 页时复制旧页或一批连续页，再切到稀疏 upper。逻辑零区和已私有化区间可直接写 | [缓冲写](../../../idaxfs/linux/idax/native_cache.c#L891-L939)和[可写映射缺页](../../../idaxfs/linux/idax/native_cache.c#L1277-L1286)按页私有化，普通脏页经块路径写回。对齐整页覆盖可跳过旧数据读取 |
| 保存与下一代 | [论文表 1](https://arxiv.org/pdf/2612.20824#page=9)只用 blk 指明块路径。本地原型在旧 VMM 退出后封层，恢复时继承父 RAM，后续块读由索引解析 | [预复制父 RAM，暂停后补脏页并同步写层](https://arxiv.org/pdf/2612.20824#page=7)。在同一一致性点封层，后继带新写层恢复，无需 guest `fsfreeze` | [冻结 ext4、原位封层并切换来源根](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L181-L256)，将[符合条件的干净页](../../../idaxfs/linux/idax/native_cache.c#L1412-L1468)交接给来源映射，RAM 导出沿用显式 ZERO |

### 哪些差异值得验证

**Shale-blk 与 IDAX 共享分层存储思路，读取新页的路径不同。** [论文 §3.2](https://arxiv.org/pdf/2612.20824#page=5)让 blk 通过 VMM 中的组合索引定位数据，复制到 guest 缓冲区。保存时已经驻留的缓存仍可通过 RAM CoW 共享。IDAX 在普通块设备之外，给 guest ext4 提供[只读来源映射](../../../IDAX_sandbox/docs/architecture.md#设备与来源)，让合格文件页在后继独立补读时也有机会共享。

**完整 Shale 与 IDAX 都能直接共享已封层数据。** [Seal 和 Commit](https://arxiv.org/pdf/2612.20824#page=11)区分保存时如何处理写层。论文[表 1](https://arxiv.org/pdf/2612.20824#page=9)还列出了用 guest OverlayFS 组合只读 pmem 下层与块设备写层的 Pmem+OvlFS。因此分层索引、RAM CoW、封层、跨代直接读取，以及泛指的“DAX 读加块写”，都已有相近设计。

IDAX 可以检验的差异在于**同一个 ext4 文件内，哪些页何时从普通缓存转为共享来源，写入后又如何重新获得共享资格**。

- 写时保留普通缓冲路径。区分创建新文件、对齐覆盖已有非零页和部分写。完整覆盖时可跳过旧页读取，部分写仍可能复制旧值。Shale 也能直接写逻辑零区，blk 同样能处理整页覆盖。
- 封层后只交接符合条件的干净页，[尾页](../../../idaxfs/linux/idax/native_tail.inc#L1-L4)等走普通缓存。后继可按[代次和文件区间](../../../idaxfs/linux/idax/native_catalog.inc#L393-L425)重新解析来源。交接后回收的页框须通过[暂停时的复核](../../../IDAX_sandbox/docs/architecture.md#显式-ram-zero)，才可用显式零记录覆盖父 RAM 的旧内容。
- 代价也不同。完整 Shale 在 KVM 扩展 EPT 写入路由，通过[宿主连接器](https://arxiv.org/pdf/2612.20824#page=8)接入标准 guest 与 Firecracker。IDAX 的正式构建也依赖[宿主 KVM 来源映射扩展](../../../docs/implementation/02-interfaces-and-protocols.md#3-host-kvm-扩展接口kvm-source-mappingpatch)，还修改了 guest 文件系统、内存管理、冻结协调和 VMM 只读映射。要验证收益，需把减少的复制与私有驻留量同冻结、交接、快照和再缺页成本一起计算。[s16](../results/s16/README.md)尚未做逐页归因。

## 实际运行的路径

1. [build.py](build.py) 校验本地 `refs/idax/release`，从两个 Git 对象中导出 Firecracker 和上游 OverlayBD 的 Rust 可变索引。对临时副本应用 [layers.rs](layers.rs)、保存钩子、XSS 兼容修正和 seccomp 系统调用白名单增量。构建时固定 Cargo.lock、musl 和离线模式，二进制、源码和内核摘要见[实测清单](../results/probes-1216/build.json)。宿主内核、原版和集成版 VMM 均保持原样。
2. [image.py](image.py) 从 C 的单来源只读 LSMT 冷基底读取映射，逐段导入独立稀疏镜像，拒绝多来源、倒序、越界和非整页记录。使用完全相同的 guest 内核字节、镜像摘要、任务配额、启动前检查、工作目录和持久 Bash。原型用 BusyBox initramfs、chroot 和 vsock 负责离线控制，仅启用 guest 回环。相对 AgentENV 的工具盘、网络、服务进程和 CLI，控制面与启动成本仍有差异。
3. **blk** 在 Firecracker 的同步 virtio-blk 路径按 4 KiB 处理请求，用上游 `MutableIndex` 查找私有页。部分写先读旧页，整页写直接更新独立稀疏文件。基底、每一代 lower、活动 upper 均要求实际文件描述符启用 `O_DIRECT`。使用 OverlayBD 索引代码，数据布局、持久化和恢复接口为本地实现，没有复用完整 OverlayBD 日志格式和异步引擎。
4. **Seal** 将可写稀疏文件映射到 virtio-pmem，guest ext4 使用 `dax=always`。有来源的区间以 KVM 只读槽直接映射到 lower，最多每槽 256 KiB。首次写触发 `KVM_EXIT_MMIO`，VMM 串行复制该槽、重放写入并将槽切到 upper。逻辑零区从开始就可直接写。该设计依赖本机只读槽支持与槽数上限，连续区域被分段，缺少论文的内核 EPT 路由、种子池和自适应预取。槽注册、重映射和复制粒度均会影响开销。
5. **两者的保存路径** 由 [vm.py](vm.py) 和 [backend.py](backend.py) 统一实现。恢复后再保存时，先将上代稀疏 RAM 复制作为新文件的起点。VMM 在 vCPU 运行时做一次脏页预复制，再标记设备队列、暂停 vCPU、导出实际私有页标记，用 Diff 补齐末轮脏页并同步 RAM、设备状态和文件。预复制期间 VMM 主线程暂缓设备事件。旧 VMM 退出后，[index.py](index.py) 原位只读封层，按每页一字节合并来源并同步索引。后继通过 `MAP_PRIVATE` 复用父 RAM，每个后继另建 upper。该路径用于同机恢复，未验证掉电恢复或跨机迁移。
6. **IDAX** 由[独立入口](../tests/run.py)调用主实验的构建校验、C 配置、执行和审计路径。额外保存 ext4 冻结、写回字节、封层和交接证据。RAM 导出包含在创建时间内，当前接口没有单独给出纯 RAM 导出的计时。

## 验证边界

首轮测试曾出现 ext4 预分配把复制范围外的零页误判成私有数据。现在已存在的 lower 页只有在 VMM 明确标记发生过写入或复制时才会变更来源，原先的空洞才通过 `SEEK_DATA` 确认新分配。回归覆盖了相邻页、显式写零及跨两代读回。

对真实安装和编译任务，独立探针同步文件并读取 ext4 FIEMAP，宿主再按物理区间从封层重建文件，比对 SHA-256。该探针验证文件确实落在父层。冷基底相同、校验和相同或恢复成功本身都不足以证明同图性能收益。正式图不插入 FIEMAP、清缓存或额外工具。

[Shale §5.4](https://arxiv.org/pdf/2612.20824#page=11)的裸设备实验中，大块顺序覆盖已有数据时 blk 可以超过可写 DAX，写逻辑零区时可写 DAX 领先。文件级构建常通过创建新文件再重命名替换旧文件。分析时结合实际写入方式区分创建、替换与原位覆盖，按[独立测试计划](../tests/README.md)核对端到端结果。
