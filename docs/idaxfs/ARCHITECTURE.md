# 实现方式

Incremental DAX 是由 ext4 文件语义、分层存储和定制 DAX 设备组成的独立文件系统。它运行于 KVM 虚拟机中：ext4 管理路径、目录、权限和 inode，Incremental DAX 管理逻辑块的来源、私有写入及跨实例共享。inode 是保存文件大小、权限和数据位置等信息的索引节点。

## 数据组织

**层**是一份具有稳定编号的不可变数据对象；**视图**是一棵从逻辑地址到层内位置的索引；**upper** 是当前实例的可写层，包含私有页缓存及写回目标。一个 checkpoint 发布一个新视图，新旧视图共用未变化的层与索引节点。

```mermaid
flowchart LR
    App[应用 read / write / mmap] --> FS[ext4 文件语义]
    FS --> View[实例的逻辑块视图]
    View --> Shared[只读层：DAX 共享访问]
    View --> Private[已修改页：私有 folio]
    Private --> Upper[写回当前 upper]
    Upper --> Seal[checkpoint 原位封层]
    Seal --> Shared
```

DAX（Direct Access，直接访问）让虚拟机的共享文件页直接映射到宿主层文件的物理页。QEMU 定制设备提供映射窗口，数据保存在普通宿主文件中。多个虚拟机访问同一层的同一偏移时，共用宿主页缓存中的物理页。

folio 是 Linux 管理内存页的对象，本实现的私有数据 folio 为 4 KiB。只读来源直接使用 DAX；已修改数据放入实例独占 folio，再写回 upper。普通 I/O 和 `MAP_SHARED` 映射访问同一份文件数据；`MAP_PRIVATE` 的改动由进程匿名内存承接。

`--inplace-seal` 将这些独占页改为宿主 tmpfs 对象中的设备页。可写缓存和封存来源使用同一物理页，checkpoint 通过写保护和索引交接切换角色。每代对应固定地址区间；持久文件继续使用 OverlayBD 格式。详见[原地封存](../performance/17-inplace-dax-seal/docs/IMPLEMENTATION.md)。

## 写时复制

三页文件 `[A, B, C]` 初始全部共享。某个实例修改 B 的几个字节时，系统只复制 B 的一个页，再修改该副本。完整页覆盖可以直接写入新内容。其他实例继续访问旧 B。

checkpoint 后，B′ 所在 upper 原文件成为新只读层。父实例和新子实例共享 `[A, B′, C]`；下一次写入进入各自的新 upper。共享身份由层编号与偏移确定。

显式范围准备提前取得目标池页引用，建立文件登记候选和 DAX 索引位置。读取继续使用共享来源；实际写入初始化待用页后发布私有状态，将文件索引原位转为私有页，并更新进程页表。索引借用 upper 的所有者引用，回收和封存先清除索引再释放所有权。连续写沿用最多 64 页的映射批次，并合并 TLB 地址翻译缓存刷新。状态和锁顺序见[第 20 轮实现](../performance/20-write-transition/docs/IMPLEMENTATION.md)。

## checkpoint 与运行期准备

checkpoint 将当前写入封存为可独立打开的快照。两次 checkpoint 之间称为一个 epoch，即一代可写生命周期。当前实现把准备工作放到应用运行期间，暂停阶段只补齐尾部并发布。

| 时段 | 工作 |
| --- | --- |
| 应用运行 | 首次修改页分配稳定物理槽；后台按 256 KiB chunk 登记变化范围、预写索引；增量准备 QEMU 映射、完成 guest 登记确认，并准备下一代 upper |
| 应用暂停 | 冻结 ext4，收齐数据与元数据；原 RAM 路径撤销映射，池路径保留映射并写保护；补齐新增范围，发布版本并切换视图 |
| 应用恢复 | 共享读缺页按新视图一次最多建立 64 页映射；首次写入执行页级 COW；后台释放旧 upper 和缓存 |

chunk 是连续 64 个 4 KiB 页组成的索引块，每块用位图标记本代修改的页。重复覆盖同一页复用物理槽与索引登记；发布时复用已持久化的索引节点。封层直接复用 upper 原文件的数据正文。

宿主向 guest 发送新增范围，guest 完成 STAGE 登记后返回 ACK（确认消息）。宿主核对代次、布局版本和总页数后推进确认游标；暂停内从该游标补齐最后的变化。STAGE 对同一绑定的来源信息读取一次，并逐范围核对边界与物理位置；绑定是一段 DAX 地址窗口与层文件区间的对应关系。

父实例的挂载、文件描述符和 VMA 保留；VMA 是进程的一段虚拟地址映射。子实例从发布后的视图创建独立挂载。数据、索引与发布记录按顺序持久化，控制器根据事务阶段恢复中断的交接。阶段与恢复规则见 [checkpoint 与恢复](details/checkpoint.md)。

## 读写与内存

共享读直接访问层文件；私有读写访问实例的 4 KiB folio。普通读写、共享 mmap 和文件别名使用同一份数据。后台将脏 folio 写回 upper，`fsync` 同步请求范围并等待设备持久化完成。干净且无映射引用的私有页可回收，后续访问从 upper 重载。

共享读采用 fault-around，即一次缺页顺带建立相邻页的页表映射。每次最多处理 64 页，共用文件范围查询和锁；只安装只读页表项，数据由应用实际访问时读取。批次限制在当前 VMA、文件范围和页表边界内，已有映射及 `MAP_PRIVATE` 匿名副本继续保留。

因此内存比较统计两类实际物理页：虚拟机文件映射页和宿主层文件页缓存，并按物理页编号去重。进程 PSS 另行展示虚拟机与后端的整体内存。定义与采集方法见[实际内存计量](details/memory.md)。

## 模块职责

| 模块 | 职责 |
| --- | --- |
| [Rust 核心](../src/) | 层目录、持久索引、视图、封层、后台准备与引用回收 |
| [guest 驱动](../linux/idax/) | 分层读取、私有页、写回、映射与 checkpoint 状态机 |
| [Linux 补丁](../linux/patches/) | ext4 普通 I/O、DAX 缺页、写检查和映射生命周期回调 |
| [宿主控制](../linux/qemu/) | 文件绑定、地址分配、事务记录、恢复与视图切换 |
| [后端服务](../src/bin/idax-overlaybd.rs) | NBD/ublk 请求、OverlayBD upper、写入回执和同步 |

NBD 通过本机 Unix socket 传送私有页写回；可选 ublk 通过 Linux 用户态块设备接口传送相同请求。第 18 轮的常驻发布、提前写出和紧凑控制描述见[实现说明](../performance/18-checkpoint-pipeline/docs/IMPLEMENTATION.md)。文件系统及存储核心以独立实例运行，AgentENV 作为实验对照和 OverlayBD 兼容来源。

[三步优化与改动](CHANGES.md) · [测试方案](TESTING.md) · [当前性能与正确性结果](RESULTS.md) · [第 16 轮实验](../performance/16-checkpoint-handoff/README.md)
