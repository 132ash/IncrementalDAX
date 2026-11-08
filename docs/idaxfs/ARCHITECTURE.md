# 实现方式

Incremental DAX 在 KVM 虚拟机中提供独立文件系统：ext4 管理路径、权限、目录和 inode，IDAX 管理逻辑块来源、私有修改和跨实例共享。inode 是保存文件大小、权限及数据位置的内核对象。guest 是虚拟机内的系统，宿主运行 QEMU 和存储服务。

## 数据与访问

**层**是不可变数据对象；**视图**将逻辑地址映射到层内位置；**upper** 是当前可写代，拥有私有页及写回目标。两次 checkpoint 之间称为一个 epoch。每代使用独立的目标池，按设备逻辑页确定固定槽。

```mermaid
flowchart LR
    App[read / pwrite / mmap] --> FS[ext4 文件语义]
    FS --> View[IDAX 文件缓存与来源视图]
    View --> Shared[共享只读层]
    View --> Private[当前 upper 私有页]
    Prepare[范围准备] --> Ready[待用池页及元数据]
    Ready --> Private
    Private --> Writeback[后台写回与 fsync]
    Private --> Seal[checkpoint 封存池]
    Seal --> Shared
```

DAX（直接访问）让共享文件页直接使用宿主层文件的物理页，多个实例可以引用同一份数据。folio 是 Linux 管理物理页的对象；当前私有数据以 4 KiB folio 管理。`read`、`pwrite` 和 `MAP_SHARED` 访问同一份内容，已形成的 `MAP_PRIVATE` 匿名副本由进程独立持有。

## 准备与首次写

范围准备提前建立池页驻留、guest 到宿主的地址映射、页引用、描述符、文件登记候选和 DAX 索引位置。准备后的读取继续使用共享来源。

首次写先初始化待用页，再发布私有状态、直接激活匹配登记、原位转换文件索引，最后更新进程页表。已有缓存、对齐的 4 KiB 整页覆盖直接复制用户输入；部分写保留旧字节，跨页及缺页输入使用锁外暂存。引用在准备对象与活动私有页之间转交。

PTE 是进程页表项，TLB 是 CPU 缓存的地址翻译。连续写最多 64 页共用映射遍历，并在每个虚拟地址区间内统一刷新 TLB，随后释放旧页引用。DAX 私有索引借用 upper 的页所有权，回收和封存先清除匹配索引。细节见[待用页](details/prepared-pages.md)和[索引转换](details/dax-transition.md)。

## 写回与持久化

私有页的脏状态由 upper 统一维护。后台按积压和设备速率选择写回预算；复制可写映射前先写保护，每批使用稳定快照。完成时核对修改序号，保留写回期间再次修改的页。

guest 通过 virtio-blk 和 NBD／ublk 将私有数据写入 OverlayBD 格式的 upper 文件。ublk 是 Linux 的用户态块设备接口。宿主共享有界写出队列，最终 fsync 或设备 FLUSH 同步数据、索引及恢复记录。持久化屏障标记已完成的写入进度。

持久索引按 64 页组成的 chunk（256 KiB 块）组织。常驻发布器复用基底根，运行期预写变化节点，checkpoint 发布已准备的根。详见[存储索引](details/storage.md)与[读写路径](details/data-path.md)。

## checkpoint

池封存把本代可写页转换为只读来源 P，下一代修改进入新池 Q。应用 PTE 和 KVM 二级映射保持原页身份，父实例保留原挂载、文件描述符和映射；消费者从发布的视图独立挂载。

| 完成方式 | 应用恢复时的状态 | 后续工作 |
| --- | --- | --- |
| durable | 数据、索引和命名根已持久化 | 释放退休缓存与维护运行时目录 |
| memory | 一致内存版本 P 已发布，Q 已接入 | 后台保存 P，发布持久根并返回 durable 确认 |

运行期准备下一代、接收成员增量并完成来源登记；暂停时冻结 ext4、补齐尾部、保护池、发布视图并切换。memory 模式下 Q 的同步等待 P 的持久化依赖。取消、重试和恢复按请求身份及代号推进，详见[checkpoint 与恢复](details/checkpoint.md)。

## 源码职责

| 模块 | 主要职责 |
| --- | --- |
| [src](../src/) | 持久索引、层目录、upper、发布、保存任务及服务 |
| [linux/idax](../linux/idax/) | 私有页、准备、缓存、写回、映射登记与 guest 控制 |
| [linux/patches](../linux/patches/) | ext4/DAX 接口、页表替换、冻结及 QEMU 支持 |
| [linux/qemu](../linux/qemu/) | 来源绑定、池管理、增量登记与 checkpoint 事务 |
| [linux/host-kvm](../linux/host-kvm/) | 保留现有映射的只读封存 |
| [tests](../tests/)／[benchmarks](../benchmarks/) | 正确性验证、实验负载及资源采集 |
