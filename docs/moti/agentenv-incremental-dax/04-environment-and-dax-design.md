# 4. A9–A13 环境准备与 DAX 实现指导

核查日期：2026-10-21；机器：`cpu-15`；当前开发分支：`independent_fs`。

**本机可以立即开展 A9 的开发和真实 DAX 测试，不需要先购买 pmem 硬件。推荐使用 QEMU/KVM + virtio-pmem + 独立测试内核。当前缺少的是项目自己的内核开发树、分层映射设备适配和混合读写文件系统实现，不是基本虚拟化能力。**

本次实际启动了测试 VM，完成普通 ext4 的只读 DAX 挂载、read 和 mmap，并观测到内核 DAX 调用。它只证明环境可用；当前 A1–A8 的 Rust 核心还没有接入可挂载文件系统，A9–A13 均未完成。

## 4.1 先分清环境准备和开发工作

| 类别 | 具体内容 | 当前结论 |
| --- | --- | --- |
| 已有存储核心 | 层登记、视图、OverlayBD 适配、共享页、私有写、封层、分叉、保存与回收 | A1–A8 有提交和测试记录；不是内核文件系统 |
| 基础测试环境 | KVM、QEMU、guest 内核、virtio-pmem、ext4 DAX | 本次实际跑通 |
| 开发环境准备 | 自己可维护的内核源码/构建输出、guest 调试工具、重复运行脚本 | 需要完善；见 4.4 |
| A9 必须新增的代码 | 核心视图导出、共享对象到设备映射、文件偏移转换、跨挂载 DAX 共享生命周期 | 未实现，安装软件不能代替这些工作 |
| A10–A12 必须新增的代码 | 混合页读写、write fault COW、失效协议、在线 checkpoint | 未实现，现成 ext4 + dm-linear 不会自动提供 |
| A13 必须新增的代码 | 后台准备、取消/重试、代际检查和映射发布 | 只有同步准备基础，尚无完整后台/内核协议 |

本阶段不需要 AgentENV server、Firecracker、VM 进程快照、OCI registry 账号或云端对象存储。先用普通 raw、真实 `.commit` 和本地压缩输入；远程路径可用本地 HTTP 服务注入延迟与错误。

## 4.2 本机实际具备什么、还缺什么

以下为本次检查结果，不沿用 10 月 19 日受限环境下“没有 `/dev/kvm`”的判断。

| 项目 | 本机状态 | 准备建议 |
| --- | --- | --- |
| 系统 | Ubuntu 24.04.2；x86_64；运行内核 `6.19.9+` | 宿主保持现状，用测试 VM 运行改过的内核 |
| KVM | `/dev/kvm` 存在；当前用户属于 kvm 组；KVM API=12；创建 VM 成功 | 已满足，无需重新配置嵌套虚拟化 |
| 权限 | 当前用户免密 sudo 可用 | 挂载、加载实验模块、故障注入优先放 guest 内做 |
| CPU/内存 | 128 逻辑 CPU；约 503 GiB RAM，检查时可用约 478 GiB | 基础测试 2–4 vCPU、2–4 GiB guest 即可；并发/调试测试建议 4–8 vCPU、8 GiB |
| 磁盘 | 项目与 `/tmp` 同在根卷，剩余约 55 GiB，使用率 94% | 最小原型可运行；完整内核、多配置构建和测试盘建议单独预留 80–120 GiB，可按实际规模缩减 |
| QEMU | `qemu-system-x86_64` 8.2.2；virtio-pmem 可用 | 已满足；本次使用 KVM，不是软件模拟 |
| 宿主物理 DAX | 未发现 `/dev/pmem*`、`/dev/dax*`；ndctl 未列出 namespace，DAX sysfs 目录无设备 | 不是阻塞项；用普通宿主文件支持 virtio-pmem。不能声称测试了真实 NVDIMM 的断电持久性 |
| 预编译 guest 内核 | `/boot/vmlinuz-6.19.9+` 及匹配模块可读；另有 Kata 内核 | 当前内核已用于本次冒烟；更换内核时必须同时更换模块/initramfs |
| 内核源码 | `/lib/modules/6.19.9+/build` 指向 `/home/yxli/linux-6.19.9-ioctl`；sudo 下确认源码和 Module.symvers 存在，目录约 31 GiB；普通用户不能遍历其父目录 | 不能说机器没有源码，但项目没有自己可直接维护的源码树。建立独立 checkout；不要直接改别人的树 |
| 系统 headers | `/usr/src` 只有 6.8.0-146/147 headers | 不能用它们编译后给 6.19.9 内核加载；推荐在自己的 guest 内核树内构建 |
| C 构建工具 | GCC 13.3、make、clang、bc、bison、flex、libssl-dev、libelf-dev、dwarves 已安装 | 已满足基本内核构建 |
| Rust | 系统 rustc/cargo 1.75；已有 `/tmp/incremental-dax-toolchain` 下 Rust 1.94 | 1.75 不能编译当前 OverlayBD；复用临时工具链可继续工作，长期应放到持久工具目录 |
| 文件系统工具 | mkfs.ext4、debugfs、dmsetup、ndctl、daxctl、xfs_io、fio、trace-cmd、perf、cpio、静态 BusyBox 已存在 | 宿主安装不意味着 guest 内已有；完整 guest 需安装对应工具 |
| 测试依赖 | attr 未安装；libaio-dev/liburing-dev 本次未查到已安装记录；未发现项目内 xfstests 套件 | A10–A12 添加 attr、相关开发包和 xfstests；小型 C 语义测试可先行 |
| 调试配置 | 当前内核有 ftrace/function tracer/kprobe/debugfs；未启用 KASAN、KCSAN、PROVE_LOCKING、FAULT_INJECTION | 普通 DAX 探测够用；并发失效和错误恢复需单独的调试内核 |
| 性能观测权限 | 宿主 perf_event_paranoid=2 | 不必修改宿主全局策略；guest root 内采样，或使用已有 sudo 做定点观测 |

资源数字只是检查时状态。不要按 128 核直接 `make -j128`；先用 `-j8` 或 `-j16`，避免在共享机器上制造不必要负载。

### 本次验证的证据

可重复入口：[`incremental-dax/linux/env/probe.py`](../../incremental-dax/linux/env/probe.py)。它创建临时的 128 MiB **普通文件**，用 `mkfs.ext4 -b 4096` 填入两页确定内容，通过 virtio-pmem 交给测试 VM；所有挂载和模块加载都发生在 guest。

```bash
cd /home/shao/IncrementalDAX_moti
python3 incremental-dax/linux/env/probe.py \
  --log /tmp/incremental-dax-env-kvm.log
```

脚本默认使用本机 6.19.9+ 内核及其模块布局；不是适用于任意发行版内核的通用安装脚本。没有 KVM 的机器可显式用 `--accel tcg` 检查功能，但不能把 TCG 时延用于性能结论。

[本次原始串口日志](../../incremental-dax/steps/A9/environment/2026-10-21-kvm.log) 包含：

```text
DEVICE_DAX
1
PAYLOAD_PASS: STATX_ATTR_DAX, read, MAP_SHARED, fd-close
dax_iomap_rw <-ext4_file_read_iter
dax_iomap_fault <-ext4_dax_huge_fault
dax_iomap_fault <-ext4_dax_huge_fault
DAX_ENV_PASS
```

这比只检查 `mount -o dax` 多验证了实际函数路径，但仍未测试分层数据、多挂载共享、页 COW 或 checkpoint。`ext4_dax_huge_fault` 是处理入口的名字，上述输出不表示已经验证了 2 MiB 大页。

## 4.3 DAX 到底应该怎样实现

### 4.3.1 明确选择的主线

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

### 4.3.2 五个实现边界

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

### 4.3.3 A9：只读路径先成立

1. 用有目录、权限、硬链接和稀疏文件的真实 ext4 数据集生成基础层；通过 A5/A6 的修改、封层生成增量视图。初始层和封层一开始就同时参与文件读取。
2. 对需要映射的页调用 A3/A4。raw 完整页保留原对象；跨层/压缩/尾页先在宿主形成一次完整页。视图是混合来源时，设备映射也必须来自它，不允许先复制成每实例完整 ext4 镜像再称为共享。
3. 将页位置导出到 guest。A9 小规模同步测试可按有限数量的层建立静态 virtio-pmem 后端，并把 A2 的连续映射编译成 `dm-linear` 表；表项单位是 512B，但测试映射边界必须满足 4KiB 对齐，连续长度不能跨越来源变化边界。
4. 用独立块设备身份挂载各实例，避免实际复用同一个 superblock/inode 被误认为多个独立实例。只读且干净的输入可用 `ro,noload,dax=always`；脏 journal 必须先在可写实例中正确恢复，不能靠 noload 忽略后宣称文件状态一致。
5. 同时检查实际 DAX 调用、两实例映射的来源身份、文件字节和数据缓存行为。

逻辑设备中的显式零区间也要正确处理：文件自身的 hole 可由文件系统返回零；设备视图内的零页则需导出可访问的零页或由定制适配器提供相应语义。不能默认普通 `dm-zero` target 也支持所需 DAX 映射。

`dm-linear` 的确提供 `.direct_access` 并把逻辑地址转换到底层 DAX 设备，因此可用于静态映射的先导验证。[Linux dm-linear 源码](https://raw.githubusercontent.com/torvalds/linux/v6.19/drivers/md/dm-linear.c)

**但两个 dm-linear 设备共享相同 PFN，并不自动构成正确的多挂载 fsdax。** 本机 6.19.9 源码中，`fs/dax.c:dax_associate_entry()` 对普通映射维护 folio 的 mapping 归属；共享映射有单独路径，由 iomap 的共享属性触发。stock ext4 不知道下面的层跨实例共享。因此 A9 必须先测试“同一 guest 中两个独立挂载同时 mmap 同一共享页”，检查内核警告、共享引用和卸载一方后的存活。

需要在 ext4 的 iomap 生成处传递真实的共享语义，并核对当前内核 `IOMAP_F_SHARED` 对读、fault、COW 和解除映射的要求；不能只加一个 flag 就宣称完成。必要时扩展 DAX 的共享条目/反向映射管理。两台 guest 有不同的内核映射元数据，可能掩盖这个问题，不能替代同一 guest 的多挂载测试。核对入口为 `fs/ext4/inode.c:ext4_set_iomap/ext4_iomap_begin` 和 `fs/dax.c:dax_insert_entry/dax_associate_entry`。

### 4.3.4 设备窗口和唯一对象：不能每页增加一个 pmem 设备

当前 core 的准备结果可能是一张 4KiB 文件，封层文件也可能只有少量页。不能为每个这样的文件永久增加一个 virtio-pmem 设备；把小文件临时填充后再复制到另一份映射镜像，也会破坏“唯一共享对象”的目标。

最终需要一个有界的映射窗口或分段 arena：

- 页登记为 `(LayerId, offset) → (宿主共享文件, file_offset)`；多个实例映射同一位置。
- 新准备页直接写到共享 arena 的未发布 slot，再原子发布；旧 raw 对齐页可通过窗口直接引用原文件位置。组合页不是按实例准备。
- 写层布局要在 A5 的分配边界扩展，预留能被设备映射的完整页位置。封层优先改变权限和身份，不在 checkpoint 时复制整个旧层。
- slot 在任何 guest PTE、内核访问或设备引用存活期间不能复用；失效确认后才能释放或改映射。设备数量和窗口管理开销不随层数无界增长。
- QEMU 8.2 的 virtio-pmem 文档明确不支持 hot-unplug。其静态后端能做小规模试验，但不足以直接提供上述动态 slot 协议。需要独立设备/VMM 适配扩展；不能假设改一张 JSON 表就能重定向已有 GPA。

arena 是共享页位置管理，不是额外的每实例缓存。若先用“复制到单一共享映射区”的过渡实现，必须记录复制量并标注 raw 直接复用/零复制封层条件尚未满足。

只读保护也需要分层落实：文件系统只读 PTE + 软件拒绝写入，不能等同于 guest 无法通过设备别名写内存。stock virtio-pmem 冒烟使用可写后端；正式只读导出应审计 VMM/设备权限和所有写通路。写保护/失效协议属于待开发接口，不是 `chmod 0444` 能代替的功能。

### 4.3.5 A10–A11：按页混合 DAX 与 block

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

### 4.3.6 A12：checkpoint 必须控制已经存在的可写 PTE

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

### 4.3.7 A13：后台只准备共享数据，不偷偷切换实例版本

后台任务 key 使用 `(LayerId, aligned_offset)`，组合页身份包含所有父来源。所有实例等待同一结果。新增有界工作队列、取消、失败传播和资源引用；完成时检查对象和请求 generation。

例如父实例已将页从只读 L0 切换成私有 W，L0 的解压任务可以为其他引用者完成，但不能把父实例重新指向 L0。只读页尚未就绪时等待或返回明确错误，不建立 per-instance 的长期 block 回退。

缺页等待不得持有会阻止完成任务/GC/checkpoint 的锁；准备线程不得被依赖它的 fault 请求耗尽。先用本地延迟输入测试，再加网络错误和取消；设备 slot 发布与 A4 状态发布必须是一个可恢复协议。

## 4.4 按顺序准备环境

以下命令为准备指导，除 4.2 的冒烟脚本外，本次没有执行软件安装、下载内核或更换宿主内核。

### 第一步：固定开发位置和持久 Rust 工具链

选择空间充足的位置，源代码/补丁仍由项目管理，构建产物和 VM 镜像放可忽略目录或单独磁盘。示例：

```bash
export DAX_WORK=/home/shao/incremental-dax-work
mkdir -p "$DAX_WORK"

# 当前临时工具链可立即复用；以后将工具链安装到持久目录。
export RUSTUP_HOME=/tmp/incremental-dax-toolchain/rustup
export CARGO_HOME=/tmp/incremental-dax-toolchain/cargo
export PATH=/tmp/incremental-dax-toolchain/rustup/toolchains/1.94.0-x86_64-unknown-linux-gnu/bin:$PATH
cargo test --manifest-path /home/shao/IncrementalDAX_moti/incremental-dax/Cargo.toml \
  --features overlaybd
```

`/tmp` 不是可靠的长期依赖。迁移工具链时同时更新 PATH、RUSTUP_HOME、CARGO_HOME；不要只复制 `cargo` 的代理可执行文件。

### 第二步：准备测试 guest 与工具

现有脚本的 initramfs 适合快速只读探测。A10 起建议使用独立 ext4 guest 根盘，另接测试设备，guest 根盘不能就是被测文件系统。guest 内安装：

```bash
sudo apt-get update
sudo apt-get install build-essential bc bison flex libssl-dev libelf-dev dwarves \
  e2fsprogs util-linux kmod cpio busybox-static python3 \
  attr acl xfsprogs fio trace-cmd libaio-dev liburing-dev
```

宿主只有缺少的包才需要补装；本机已有绝大多数基础工具。网络层测试仅需 guest/host 可达的本地 HTTP 服务，不必接真实云存储账号。

guest 测试盘建议先用 128–512 MiB 小数据集；增加独立 scratch 盘用于文件系统回归。格式化命令只针对一次性实验盘。跨实例测试用不同的逻辑设备/挂载实例，共享 lower 对象，私有 upper 分开。

### 第三步：建立自己的内核开发树

本机已有别人的完整源码，但不应在那个目录开发。可重新取得 Linux stable 源码，例如使用与当前实验相近的 6.19.9；选定的是开发基线，不是新增版本核验流程：

```bash
git clone --depth 1 --branch v6.19.9 \
  https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git "$DAX_WORK/linux"
export DAX_KERNEL="$DAX_WORK/linux"
export DAX_BUILD="$DAX_WORK/build-basic"
mkdir -p "$DAX_BUILD"
make -C "$DAX_KERNEL" O="$DAX_BUILD" x86_64_defconfig
```

上游源码和本机带 `+` 的自定义内核不是同一构建结果。后续运行自己编出的 bzImage 和模块即可，不要求与宿主内核一致；也不能把上游构建的模块直接混装进现有 6.19.9+ guest。

以最小 x86_64 配置起步，避免继承宿主所有驱动和巨大调试输出。至少确保下面这些能力进入最终 `.config`，早期 guest 启动所需驱动推荐内建 `=y`：

```text
CONFIG_64BIT=y
CONFIG_BLOCK=y
CONFIG_BLK_DEV_INITRD=y
CONFIG_DEVTMPFS=y
CONFIG_DEVTMPFS_MOUNT=y
CONFIG_PCI=y
CONFIG_VIRTIO=y
CONFIG_VIRTIO_PCI=y
CONFIG_VIRTIO_BLK=y
CONFIG_VIRTIO_PMEM=y
CONFIG_ZONE_DEVICE=y
CONFIG_LIBNVDIMM=y
CONFIG_BLK_DEV_PMEM=y
CONFIG_ND_PFN=y
CONFIG_NVDIMM_PFN=y
CONFIG_DAX=y
CONFIG_FS_DAX=y
CONFIG_EXT4_FS=y
CONFIG_EXT4_FS_POSIX_ACL=y
CONFIG_EXT4_FS_SECURITY=y
CONFIG_JBD2=y
CONFIG_BLK_DEV_DM=y
CONFIG_PROC_FS=y
CONFIG_SYSFS=y
CONFIG_TMPFS=y
CONFIG_SERIAL_8250=y
CONFIG_SERIAL_8250_CONSOLE=y
CONFIG_DEBUG_FS=y
CONFIG_FTRACE=y
CONFIG_FUNCTION_TRACER=y
CONFIG_KPROBE_EVENTS=y
CONFIG_KALLSYMS=y
```

这是一份能力清单，不应直接拿它覆盖完整 `.config`。用 `menuconfig` 或 `scripts/config --file "$DAX_BUILD/.config"` 调整，再运行 `olddefconfig`；部分符号由依赖自动选中，要看最终配置。`DM_LINEAR` 不是需要单独打开的配置项，linear target 随 device mapper 构建。virtio-pmem 不要求 ACPI NFIT；只有另测 NVDIMM 模拟时才需要对应配置和 namespace 准备。

```bash
make -C "$DAX_KERNEL" O="$DAX_BUILD" olddefconfig
make -C "$DAX_KERNEL" O="$DAX_BUILD" -j8 bzImage modules
make -C "$DAX_KERNEL" O="$DAX_BUILD" \
  INSTALL_MOD_PATH="$DAX_WORK/guest-modules" modules_install
```

把 `arch/x86/boot/bzImage` 和匹配的模块放入测试 guest，不执行宿主 `make install`，不更改宿主引导项。独立内核应使用自己的 LOCALVERSION，以免混淆模块目录。C 的 ext4/设备扩展不要求打开内核 Rust；控制端继续使用用户态 Rust。

### 第四步：建立两类调试内核

| 配置 | 用途 | 建议能力 |
| --- | --- | --- |
| 基础功能/性能 | A9 路径、A10 语义、时延和复制量 | ftrace、kprobe、debugfs；正常优化构建 |
| 锁和内存检查 | A11/A12 fault、truncate、checkpoint、GC 竞争 | PROVE_LOCKING/LOCKDEP、DEBUG_VM、KASAN；开发的故障注入开关 |
| 数据竞争检查（单独构建） | A11–A13 页状态、任务取消/发布 | KCSAN；不要默认与 KASAN 混装到一个配置中 |

`CONFIG_FAULT_INJECTION` 及所需的 `FAILSLAB`、`FAIL_PAGE_ALLOC`、`FAIL_MAKE_REQUEST` 等可按实际测试启用；更关键的是给本项目的“冻结、撤销映射、发布、解除冻结”边界设置确定性故障点。随机内存故障不能代替这些事务边界测试。

### 第五步：建立重复测试入口和观测

- A9：宿主 fixture 生成/导入、内核视图加载、两挂载读取、DAX trace、共享对象验证，退出后保存串口与计数。
- A10：对照普通 ext4 的相同操作序列；补充 xfstests 中适用的 generic 用例，使用独立 scratch 盘。上游入口：[xfstests 仓库](https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git/)。
- A11：C 程序控制多进程 barrier，混合 mmap 指针写、pread/pwrite、truncate 和 munmap；对确定顺序的结果给出断言。
- A12：持续写入期间执行 checkpoint，逐个失败点恢复；记录未 fsync 写、打开后 unlink、长寿命 fd 和匿名 MAP_PRIVATE 页。
- A13：可调延迟/错误输入源、有界队列压力、任务取消、乱序完成，以及 checkpoint/GC 竞争。

每个步骤仍放入 `incremental-dax/steps/A9` 至 `A13` 各自的说明、测试脚本和真实结果。先完成当前步骤验收再提交进入下一步，不用“环境探测通过”替代步骤通过。

## 4.5 每步需要的环境与完成证据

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

## 4.6 实施建议与当前停止线

可以直接开始的工作：复跑本文环境脚本，建立独立内核树，先做 A9 的 **两实例、同一共享页、两个独立 inode 的只读 mmap**。这项测试会尽早暴露跨挂载 DAX 归属问题，比先铺大规模设备表更有价值。

接着把当前 Rust 视图真正导出到 DAX 设备，加入基础层和封层混合输入；A9 验收通过后再进入 A10。最终 A10–A13 采用扩展 ext4/文件数据路径和共享设备协议，不能用 stock ext4 加挂载参数作为完整实现方案。

当前明确未完成：分层挂载、跨挂载共享 iomap、受控只读设备导出、动态映射窗口、混合页缓存、在线 mmap/checkpoint、后台准备。购买 pmem、安装 ndctl 或开启 sudo 都不会自动补齐这些代码。
