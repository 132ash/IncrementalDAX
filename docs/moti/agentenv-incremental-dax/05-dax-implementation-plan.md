# 5. DAX 实现计划（A9–A13）

本文只描述尚待实现的文件系统和设备协议；已经完成的环境、启动命令和结果见
[已准备的环境](04-prepared-environment.md)。工作目录统一为
`/home/shao/IncrementalDAX_moti/incremental-dax`。

修改目标是 **guest 内核中的文件系统**。宿主运行共享层管理和 VMM；当前无需更换
宿主内核或修改宿主启动项。原生 ext4 环境测试通过，不代表 A9–A13 已完成。

## 5.1 实现主线和模块边界

### 5.1.1 明确选择的主线

**保留 AgentENV 的 OverlayBD 输入语义和 ext4 的目录/inode/块分配，在独立 Linux 实验分支实现按页分流的文件数据路径：不可变页走 DAX，共享同一宿主对象；修改页使用实例私有 folio 和 block 写层。** 这是本项目需要开发的文件系统能力。

普通文件路径上的 mmap 并不等于 fsdax。当前 [`shared_pages.rs`](../../incremental-dax/src/shared_pages.rs) 调用的是用户态 `mmap`，证明同一宿主文件页可共享，但不能把返回指针直接交给 guest 内核，也不能给普通文件设置一个标志就变成 DAX 设备。

在测试 VM 中，virtio-pmem 把宿主文件映射成 guest 可直接寻址的内存区域，文件系统借助设备的 DAX 地址转换，将文件数据映射到用户页表。该方案省去 guest 文件数据缓存；宿主文件缓存仍然存在，是共同的数据载体。QEMU 的官方说明也明确区分 virtio-pmem 与真实 NVDIMM，并说明它需要相应的刷新协议且不支持 MAP_SYNC。[QEMU virtio-pmem 文档](https://raw.githubusercontent.com/qemu/qemu/v8.2.2/docs/system/devices/virtio-pmem.rst)

```text
应用 read / mmap
  → ext4 解释 inode 和文件 extent：文件 offset → 逻辑设备 offset
  → 实例当前页表/视图：逻辑页 → ZERO / SHARED / PRIVATE
      SHARED → (LayerId, layer_offset)
             → 唯一共享宿主对象 + 文件 offset
             → 设备窗口/slot → guest DAX 地址
             → read 从映射地址复制到用户缓冲区；mmap 建立只读 PTE
      PRIVATE → 当前实例私有 folio
              → read/write/MAP_SHARED 共享这个 folio
              → writeback / fsync → 私有 block 层
      ZERO → 零内容；首次写走同样的私有页分配
```

这里要区分三种地址：文件偏移、文件系统逻辑块偏移、共享层内偏移。A2 只处理后两者之间的转换，不能拿文件偏移直接查 A2；设备 PFN/GPA 则只是运行时映射位置，不是持久层身份。

### 5.1.2 五个实现边界

以下是建议接口和待实现契约，不是当前已经可调用的 API。

| 模块 | 职责 | 接口需要表达的内容 |
| --- | --- | --- |
| 存储控制端 | 复用 A1–A8；接收 OverlayBD 原始/解压字节；管理层与视图 | 查询结果包含 LayerId、offset、长度、视图代际；不把路径当身份 |
| 设备导出端 | 把 A4 的共享文件位置提供给 guest，维持映射引用 | 对象句柄、设备 slot、slot 内偏移、长度、读写权限、generation、lease |
| 内核视图与 block 前端 | 统一元数据 BIO 和文件数据查询；处理完整页 COW | 当前索引镜像、私有页位置、读/写/flush/discard；同一逻辑地址只有一个最新版本 |
| ext4 文件数据适配 | 文件偏移转换、按页 read/write/fault 分流、truncate/失效同步 | 映射状态、写入准入、范围锁、PTE/folio 生命周期；不解析 `.commit` |
| checkpoint 控制 | 协调修改暂停、映射撤销、数据/元数据写回、视图发布 | prepare/finish/abort、提交代际和可恢复/终止状态 |

Rust 核心不能直接当作 Linux 内核函数调用。建议控制面通过明确的 ioctl/virtqueue 消息发布已验证索引和准备结果，内核维护查询所需的当前索引；fault 命中已准备页不往返用户态。首次缺页可提交准备请求、释放不适合跨等待持有的锁，然后重试并校验 generation。

控制消息不能只有“路径 + offset”。guest 看不到宿主 fd；内核/设备映射存活期间也必须把 lease 反馈给宿主，否则现有用户态 GC 会误以为无人使用。发布、解除映射和释放引用必须有可确认的顺序。

### 5.1.3 A9：只读路径先成立

1. 用有目录、权限、硬链接和稀疏文件的真实 ext4 数据集生成基础层；通过 A5/A6 的修改、封层生成增量视图。初始层和封层一开始就同时参与文件读取。
2. 对需要映射的页调用 A3/A4。raw 完整页保留原对象；跨层/压缩/尾页先在宿主形成一次完整页。视图是混合来源时，设备映射也必须来自它，不允许先复制成每实例完整 ext4 镜像再称为共享。
3. 将页位置导出到 guest。A9 小规模同步测试可按有限数量的层建立静态 virtio-pmem 后端，并把 A2 的连续映射编译成 `dm-linear` 表；表项单位是 512B，但测试映射边界必须满足 4KiB 对齐，连续长度不能跨越来源变化边界。
4. 用独立块设备身份挂载各实例，避免实际复用同一个 superblock/inode 被误认为多个独立实例。只读且干净的输入可用 `ro,noload,dax=always`；脏 journal 必须先在可写实例中正确恢复，不能靠 noload 忽略后宣称文件状态一致。
5. 同时检查实际 DAX 调用、两实例映射的来源身份、文件字节和数据缓存行为。

逻辑设备中的显式零区间也要正确处理：文件自身的 hole 可由文件系统返回零；设备视图内的零页则需导出可访问的零页或由定制适配器提供相应语义。不能默认普通 `dm-zero` target 也支持所需 DAX 映射。

`dm-linear` 的确提供 `.direct_access` 并把逻辑地址转换到底层 DAX 设备，因此可用于静态映射的先导验证。[Linux dm-linear 源码](https://raw.githubusercontent.com/torvalds/linux/v6.19/drivers/md/dm-linear.c)

**但两个 dm-linear 设备共享相同 PFN，并不自动构成正确的多挂载 fsdax。** 本机 6.19.9 源码中，`fs/dax.c:dax_associate_entry()` 对普通映射维护 folio 的 mapping 归属；共享映射有单独路径，由 iomap 的共享属性触发。stock ext4 不知道下面的层跨实例共享。因此 A9 必须先测试“同一 guest 中两个独立挂载同时 mmap 同一共享页”，检查内核警告、共享引用和卸载一方后的存活。

需要在 ext4 的 iomap 生成处传递真实的共享语义，并核对当前内核 `IOMAP_F_SHARED` 对读、fault、COW 和解除映射的要求；不能只加一个 flag 就宣称完成。必要时扩展 DAX 的共享条目/反向映射管理。两台 guest 有不同的内核映射元数据，可能掩盖这个问题，不能替代同一 guest 的多挂载测试。核对入口为 `fs/ext4/inode.c:ext4_set_iomap/ext4_iomap_begin` 和 `fs/dax.c:dax_insert_entry/dax_associate_entry`。

### 5.1.4 设备窗口和唯一对象：不能每页增加一个 pmem 设备

当前 core 的准备结果可能是一张 4KiB 文件，封层文件也可能只有少量页。不能为每个这样的文件永久增加一个 virtio-pmem 设备；把小文件临时填充后再复制到另一份映射镜像，也会破坏“唯一共享对象”的目标。

最终需要一个有界的映射窗口或分段 arena：

- 页登记为 `(LayerId, offset) → (宿主共享文件, file_offset)`；多个实例映射同一位置。
- 新准备页直接写到共享 arena 的未发布 slot，再原子发布；旧 raw 对齐页可通过窗口直接引用原文件位置。组合页不是按实例准备。
- 写层布局要在 A5 的分配边界扩展，预留能被设备映射的完整页位置。封层优先改变权限和身份，不在 checkpoint 时复制整个旧层。
- slot 在任何 guest PTE、内核访问或设备引用存活期间不能复用；失效确认后才能释放或改映射。设备数量和窗口管理开销不随层数无界增长。
- QEMU 8.2 的 virtio-pmem 文档明确不支持 hot-unplug。其静态后端能做小规模试验，但不足以直接提供上述动态 slot 协议。需要独立设备/VMM 适配扩展；不能假设改一张 JSON 表就能重定向已有 GPA。

arena 是共享页位置管理，不是额外的每实例缓存。若先用“复制到单一共享映射区”的过渡实现，必须记录复制量并标注 raw 直接复用/零复制封层条件尚未满足。

只读保护也需要分层落实：文件系统只读 PTE + 软件拒绝写入，不能等同于 guest 无法通过设备别名写内存。stock virtio-pmem 冒烟使用可写后端；正式只读导出应审计 VMM/设备权限和所有写通路。写保护/失效协议属于待开发接口，不是 `chmod 0444` 能代替的功能。

### 5.1.5 A10–A11：按页混合 DAX 与 block

**不要通过修改整个 inode 的 S_DAX 开关来切换单页。** Linux 当前的 ext4 读和 fault 入口按 inode 选择 DAX 路径；这不等于已有“一个 inode 内任意混合 DAX 条目和普通缓存页”的支持。[ext4 文件操作源码](https://raw.githubusercontent.com/torvalds/linux/v6.19/fs/ext4/file.c)

建议为实验文件系统增加显式页状态表，并将只读 DAX 条目和私有缓存管理隔离，统一由新的 read/write/fault 调度器访问。不能把普通 folio 随意塞到 stock DAX 的同一个 XArray，然后继续调用默认回写/截断代码。私有 folio 的所有者、脏状态、writeback 和 mmap 反向映射都必须有一致的协议。

首次写只读页的顺序应为：

1. 取得当前实例的文件/逻辑页更新权限，检查没有 checkpoint 禁写或 truncate 冲突。
2. 部分页写读取旧页补齐一张完整私有页；完整覆盖可跳过旧页读取。新 folio 尚未发布。
3. 阻止新的旧页 fault，撤销当前实例旧只读 PTE，等待必要的 TLB/在途访问同步；其他实例映射不受影响。
4. 更新当前页的版本和私有位置，使 read、write、MAP_SHARED 都指向同一个私有 folio；提交本次修改后恢复访问。
5. writeback、fsync 和 checkpoint 将完整页写入私有 block 层。目录、位图、inode、journal 的 BIO 也必须进入同一实例的层，不得直写共享 lower。

这里“私有 block 层”仍可有普通 RAM folio 作为写缓存。允许复制被修改页；不允许因文件可写而提前把所有未修改页复制到每实例缓存。

`MAP_SHARED|PROT_WRITE` 的首次写 fault 必须进入同一 COW 流程；`write()` 修改已经只读 mmap 的页也必须撤销旧映射。`MAP_PRIVATE` 写由匿名 COW 保存，不进入文件层，checkpoint 不能丢掉已经生成的匿名页。truncate/hole punch 要同步文件大小、extent、页状态、PTE 和回收引用；EOF 后的 fault 按文件映射语义处理。

这个混合 fault 路径是实际内核开发难点，不能承诺直接组合两个现成 helper 就成立。先实现 4KiB PTE，跨来源的大页返回 fallback；大页 COW 和性能优化留到基本语义稳定后。普通只读区间可复用 `dax_iomap_rw/dax_iomap_fault`，私有区间必须由对应 folio 路径接管。[Linux DAX 接口说明](https://docs.kernel.org/filesystems/dax.html)

### 5.1.6 A12：checkpoint 必须控制已经存在的可写 PTE

建议事务顺序：

1. 设置实例进入 checkpoint 状态，阻止新的系统调用写入和写 fault；等待已进入的写操作结束。
2. 撤销/写保护现有 MAP_SHARED 可写 PTE，完成必要的 TLB 同步，再获取稳定的脏页集合。仅调用 fsfreeze 并不能未经验证就保证所有已建立的指针写都停止。
3. 完成数据、目录、inode、journal 的写回和提交，再次检查没有晚到脏页；flush 到实际宿主写层。设备的刷新完成必须意味着对应持久化完成。
4. 持久记录意图，关闭旧写权限，将私有层登记成只读层并发布新视图；这部分复用 A6/A8 的事务语义。
5. 撤销父实例已封层页的旧私有映射，去掉不再需要的旧私有缓存，让父和子都指向同一共享对象；保留原 inode、fd 和 VMA。
6. 接上新空写层，发布代际，再解除 checkpoint 状态。下一次写 fault 形成新私有页。

存活的 fd/VMA 可在下一次访问重新 fault，应用不需要重新打开文件。不能用卸载重挂或重启应用绕开这一步。

失败恢复要按阶段区分：发布前能证明无旧数据冻结时可回退；冻结/发布之后不能重开旧层写权限。还要覆盖已 unlink 但 fd 存活的 inode，以及 ext4 orphan/journal 恢复：**从文件系统视图新挂载一个子实例，不会自动重建父进程的 fd 引用。** A12 需要说明这类 inode 在运行父实例、保存视图和新子挂载中的保留/清理规则；完整进程 fd 恢复是后续 B 阶段的问题。

当前 core 的 JSON 视图保存会重写全量索引，故障测试也不等于断电测试。A12 的小增量成本验收要分别记录数据复制与索引写入量，后续把共享索引节点持久化为增量，否则不能宣称总封层成本只与新增数据有关。

### 5.1.7 A13：后台只准备共享数据，不偷偷切换实例版本

后台任务 key 使用 `(LayerId, aligned_offset)`，组合页身份包含所有父来源。所有实例等待同一结果。新增有界工作队列、取消、失败传播和资源引用；完成时检查对象和请求 generation。

例如父实例已将页从只读 L0 切换成私有 W，L0 的解压任务可以为其他引用者完成，但不能把父实例重新指向 L0。只读页尚未就绪时等待或返回明确错误，不建立 per-instance 的长期 block 回退。

缺页等待不得持有会阻止完成任务/GC/checkpoint 的锁；准备线程不得被依赖它的 fault 请求耗尽。先用本地延迟输入测试，再加网络错误和取消；设备 slot 发布与 A4 状态发布必须是一个可恢复协议。

## 5.2 每步需要的环境与完成证据

| 步骤 | 最低环境 | 必须观察到什么 | 当前剩余工作 |
| --- | --- | --- | --- |
| A9 | 一台 KVM guest、ext4、DAX 映射设备、至少两个独立挂载 | 初始/封层数据同路读取；字节和元数据一致；实际 DAX 调用；相同共享对象；无重复数据缓存和共享映射警告 | 视图/设备导出、跨挂载共享语义、完整验收脚本 |
| A10 | 同一环境 + 私有 block 后端 + 可写 FS 前端 | 一页写只私有化受影响页；目录/硬链接/rename/unlink/fd 语义；各实例隔离 | inode 内混合路径、元数据 BIO COW、失效协调 |
| A11 | 多进程 guest + 锁/内存检查内核 | read/write/MAP_SHARED 一致；MAP_PRIVATE 不污染文件；truncate/fault 无 UAF；父子共享只读页 | 定制 fault、PTE 撤销、私有 folio 和引用生命周期 |
| A12 | A11 环境 + 可控 checkpoint 与故障注入 | fd/VMA 不关闭即可连续封层；父子都回到同一共享对象；失败无半发布/旧层写入 | 内核冻结/刷新协议、宿主持久发布握手、恢复及 orphan 语义 |
| A13 | A12 环境 + 延迟/错误源 + 内存压力 | 同页只准备一次；队列有界；乱序/取消不改变当前版本；无泄漏和隐藏副本 | 后台执行、slot 发布、代际检查及 reclaim 测试 |

DAX 验收必须结合三类证据：

1. **路径**：只读文件 `read` 和 `mmap` 确实经过 DAX；记录读字节数、fault 数和准备等待，不能只看 statx。
2. **身份与共享**：跟踪 `实例逻辑页 → LayerId/offset → 宿主对象/offset → guest 映射`。同一 guest 可比较设备页身份；跨 guest 不能比较 GPA 数值来证明宿主物理共享。宿主应检查后端 inode/offset 与实际共享驻留，必要时在有权限时读取映射页信息。
3. **缓存与成本**：检查目标文件是否存在多余的 guest 数据 folio；不能把 DAX 的索引/exceptional entry 或 ext4 元数据缓存当成数据副本。记录私有页数、COW 字节、封层数据/索引写入、准备/映射开销、端到端延迟。统计 `Cached` 总量或对 DAX 文件调用 mincore 都不足以独立证明无数据缓存。

自然回收测试应证明内存压力之后仍回到同一个共享对象，而不是依靠永久 pin 住所有宿主页。优先在 VM 或受控进程组内施压，不对共享宿主反复执行全局 drop_caches。

## 5.3 实施建议与当前停止线

可以直接开始的工作：使用已经准备的独立 guest 内核和测试根盘，先做 A9 的 **两实例、同一共享页、两个独立 inode 的只读 mmap**。这项测试会尽早暴露跨挂载 DAX 归属问题，比先铺大规模设备表更有价值。

接着把当前 Rust 视图真正导出到 DAX 设备，加入基础层和封层混合输入；A9 验收通过后再进入 A10。最终 A10–A13 采用扩展 ext4/文件数据路径和共享设备协议，不能用 stock ext4 加挂载参数作为完整实现方案。

当前明确未完成：分层挂载、跨挂载共享 iomap、受控只读设备导出、动态映射窗口、混合页缓存、在线 mmap/checkpoint、后台准备。购买 pmem、安装 ndctl 或开启 sudo 都不会自动补齐这些代码。
