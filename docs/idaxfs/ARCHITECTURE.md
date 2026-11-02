# 实现方式

Incremental DAX 将初始镜像和 checkpoint 产生的只读内容统一为可共享的文件层。文件系统运行于 KVM guest 中：ext4 管理路径、目录、权限和 inode，Incremental DAX 管理逻辑块的来源、私有写入及跨实例共享。inode 是保存文件大小、权限和数据位置等信息的索引节点。

## 数据组织

**层**是一份具有稳定编号的不可变数据对象；**视图**是一棵从逻辑地址到层内位置的索引；**upper** 是当前实例接收写入的私有文件。一个 checkpoint 发布一个新视图，新旧视图共用未变化的层与索引节点。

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

DAX（Direct Access，直接访问）让 guest 文件页映射到宿主层文件的内存页。这里使用普通宿主文件和 QEMU 定制设备。多个 VM 访问同一层的同一偏移时，共用宿主页缓存中的物理页。

folio 是 Linux 管理内存页的对象，本实现的私有数据 folio 为 4 KiB。只读来源直接使用 DAX；已修改数据放入实例独占 folio，再写回 upper。普通 I/O 和 `MAP_SHARED` 映射访问同一份文件数据；`MAP_PRIVATE` 的改动由进程匿名内存承接。

## 写时复制

三页文件 `[A, B, C]` 初始全部共享。某个实例修改 B 的几个字节时，系统只复制 B 的一个页，再修改该副本。完整页覆盖可以直接写入新内容。其他实例继续访问旧 B。

checkpoint 后，B′ 所在 upper 原文件成为新只读层。父实例和新子实例共享 `[A, B′, C]`；下一次写入进入各自的新 upper。共享身份由层编号与偏移确定。

## checkpoint

控制器暂停使用该文件系统的应用任务，内核继续完成写回。guest 冻结 ext4、导出改动页并撤销旧写入口；宿主将 upper 原 inode 封成只读层，发布索引与 DAX 绑定；guest 安装新视图和空 upper，再恢复任务。

数据正文在封层时直接复用原文件。运行时映射只更新本轮变化的页。父实例的挂载、fd、inode 和 VMA 保留；VMA 是进程的一段虚拟地址映射。子实例从发布后的视图创建独立挂载。

## 模块职责

| 模块 | 职责 |
| --- | --- |
| [Rust 核心](../src/) | 层目录、持久索引、视图、封层、后台准备与引用回收 |
| [guest 驱动](../linux/idax/) | 分层读取、私有页、写回、映射与 checkpoint 状态机 |
| [Linux 补丁](../linux/patches/) | ext4 普通 I/O、DAX 缺页、写检查和映射生命周期回调 |
| [宿主控制](../linux/qemu/) | 文件绑定、地址分配、事务记录、恢复与视图切换 |
| [后端服务](../src/bin/idax-overlaybd.rs) | NBD 请求、OverlayBD upper、写入回执和同步 |

NBD 是网络块设备协议；本实验用本机 Unix socket 在 QEMU 和后端服务间传送私有页写回。文件系统及存储核心以独立实例运行，AgentENV 作为实验对照和 OverlayBD 兼容来源。
