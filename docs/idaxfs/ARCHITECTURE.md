# 总体架构

## 1. 要解决的问题

多个 Agent VM 往往从同一镜像或 checkpoint 出发，重复导入依赖、搜索代码和运行测试。普通块设备方案会在每个 guest 内缓存一份文件内容。IDAX 把不可变文件页放在宿主共享文件缓存中，各 VM 映射同一来源文件的同一偏移，从而使用同一物理页。

例如，父 VM 安装依赖并生成文件 `f`，随后保存 checkpoint，派生三个 child。四个 VM 读 `f` 时共享封存文件中的正文；某个 child 修改其中一页时，只为它创建私有页。下次 checkpoint 封存修改后，新版本也成为可共享来源。

这里的 DAX 表示 guest 文件页直接映射宿主来源。实验使用普通存储上的封存文件和宿主 DRAM 文件缓存，未使用物理持久内存。正文不在宿主缓存时，仍需存储 I/O。

## 2. 组件分工

| 组件 | 位置 | 职责 |
| --- | --- | --- |
| ext4 | guest | 路径、目录、权限、inode、文件布局和日志 |
| Linux 文件缓存 | guest | 保存私有修改及普通文件范围，负责脏页、写回和回收 |
| IDAX 内核模块与 ext4 接口 | guest | 查来源清单，安装共享范围，处理写入转换和映射失效 |
| OverlayBD native 后端 | host | 当前写层、封存层、逻辑块索引、同步和持久快照 |
| IDAX QEMU 设备 | host | 绑定只读来源，保存设备状态，管理来源策略 |
| KVM 扩展 | host | 建立 guest 物理地址到宿主物理页的映射，配合回收撤销映射 |
| Python 控制器 | host | 准备清单、启动、checkpoint、缓存交接、VM 保存恢复 |

项目可以独立构建和实验。当前磁盘格式及文件语义分别来自 OverlayBD 和 ext4；共享路径、清单和恢复协调由 IDAX 实现。

## 3. 两条文件数据路径

```mermaid
flowchart TB
    App[应用 read / write / mmap] --> Ext4[ext4 文件语义]
    Ext4 --> Index[同一 inode 的文件缓存索引]
    Index --> Shared[共享范围：文件偏移到封存来源]
    Index --> Private[普通 folio：私有修改及普通缓存]
    Shared --> Map[IDAX 设备与 KVM 映射]
    Map --> Source[宿主共享文件缓存]
    Source --> Sealed[OverlayBD 封存层]
    Private --> Block[ext4 写回 / virtio-blk / ublk]
    Block --> Upper[当前 VM 的 OverlayBD 写层]
    Upper -->|checkpoint 原位封层| Sealed
```

共享范围与普通页保存在同一 inode 的 `mapping->i_pages` 索引中。某个偏移已有普通 folio 时，以它的当前内容为准；共享范围描述其余可直接访问的不可变页。folio 是 Linux 管理文件缓存的内存单位，当前共享转私有路径使用普通 4 KiB 页。

`read/pread` 从共享来源复制到应用缓冲区；`mmap` 让应用页表直接指向来源。应用缓冲区、解释器堆和栈仍属于各 VM。访问与首次写入见[文件访问](FILE-ACCESS.md)。

## 4. 三种坐标

文件系统、存储层和 VM 映射各有自己的地址，来源清单将它们关联起来。

| 坐标 | 示例 | 作用 |
| --- | --- | --- |
| 文件坐标 | inode 代次、文件偏移 4096 | 标识应用内容，文件重建后代次变化 |
| 封存来源坐标 | 层 UUID、来源文件偏移 | 表示当前版本的持久正文，可跨 VM 复用 |
| 运行时设备坐标 | binding、generation、aperture offset | 指定 guest 和 QEMU 映射位置 |

binding 是来源绑定，generation 区分绑定代次；aperture 是设备预留的 guest 地址区域。虚拟地址覆盖、设备页描述、实际正文驻留分别计量。建立大的虚拟绑定只建立地址关系，正文和设备描述按使用范围准备。

初始镜像通过 FIEMAP 取得“文件偏移→逻辑盘位置”，再与 OverlayBD 合并索引相交，得到“文件偏移→封存来源”。这项工作在镜像准备时完成。运行时查询清单，checkpoint 更新变化文件。格式与流程见[来源清单](SOURCE-CATALOG.md)。

## 5. 一次完整生命周期

1. **准备镜像。** 封存基础层，记录文件布局，编译只读来源清单；可根据训练访问记录聚集文件布局。
2. **启动。** 核对来源身份，建立绑定，以二进制批次发布共享记录，提前登记训练范围的设备页描述。
3. **执行工具。** read/mmap 按实际访问激活共享范围；私有写入进入普通 folio。宿主根据访问窗口读取正文。
4. **普通 checkpoint。** 冻结并写回，原位封层，更新变化文件清单，解冻；父 VM 保留现有普通 folio。
5. **实际分支。** 将选中的驻留普通页交接到封存来源，保存 RAM/device 状态，恢复 child 并准备热范围映射。
6. **继续与回收。** 各分支独立写入。无引用的映射与设备描述退出；工具之间回收未使用的来源缓存。

普通 checkpoint 侧重持久化；分支准备还包含文件页交接和完整 VM 保存恢复。详细过程见[Checkpoint 文档](NATIVE-CHECKPOINT.md)。

## 6. 主要设计选择

| 选择 | 解决的问题 | 代价 |
| --- | --- | --- |
| 普通 folio 管理修改 | 复用 ext4/Linux 写回和回收 | 首次写共享页需要转换并更新别名 |
| 原位封层 | 复用数据文件 inode 和正文偏移 | 仍需写回、索引和配置同步 |
| 预生成只读清单 | 把全树发现、来源解析和编码移到镜像准备 | 镜像、训练输入或策略变化后重新编译 |
| 按活跃范围登记设备描述 | 降低每 VM 固定内存 | 新范围首访需要登记 |
| 来源大页与访问窗口 | 减少 I/O 请求及 EPT 建表 | 可能带入未使用的相邻正文 |
| 未训练小文件走普通缓存 | 减少碎片 I/O 和低密度共享 | 这部分缓存仍按 VM 重复 |
| fanout 时交接 | 普通 rollout 保留热缓存，减少反复转换 | 分支准备多出交接工作 |

## 7. 源码导航

| 入口 | 内容 |
| --- | --- |
| [native_cache.c](../linux/idax/native_cache.c)、[native_catalog.inc](../linux/idax/native_catalog.inc) | 共享范围、私有化、PTE、清单安装与修改记录 |
| [page_map.c](../linux/idax/page_map.c)、[uapi.h](../linux/idax/uapi.h) | 设备页描述和 guest 控制接口 |
| [prepared_catalog.py](../linux/qemu/prepared_catalog.py)、[native_catalog.py](../linux/qemu/native_catalog.py) | 离线清单、运行时关联、增量和交接 |
| [native.py](../linux/qemu/native.py)、[native_memory.py](../linux/qemu/native_memory.py) | 来源 FD、QMP 绑定、VM 保存恢复 |
| [idax.c](../linux/qemu/idax.c)、[source_cache.py](../linux/qemu/source_cache.py) | QEMU 设备、来源策略和缓存回收 |
| [native.rs](../src/bin/support/native.rs) | 存储服务、同步屏障、来源查询、checkpoint |
| [native_snapshot.rs](../../baselines/AgentENV/storage/overlaybd/src/image/native_snapshot.rs) | 原位封层、配置发布和恢复 |
| [内核补丁](../linux/patches/)、[KVM 补丁](../linux/host-kvm/) | ext4、文件缓存、地址转换与内核配置 |

`upper.c`、`pool.c` 和 Rust 自有视图/保存代码保留早期池路线；当前 native 路径从上表进入。路线变化见[设计演进](CHANGES.md)。
