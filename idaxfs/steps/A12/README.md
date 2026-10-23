# A12：暂停窗口内原位封层和增量发布

本步完成计划 5.1.6 的真实文件系统闭环：应用保持原挂载、inode、fd、VMA，修改页写回独立
upper；暂停应用后把**同一个宿主文件**变为只读层，新增 DAX 绑定，安装增量，接上新 upper。
两轮 checkpoint 后父实例继续运行，新子挂载分别读取两个历史视图。结果见 [RESULTS.md](RESULTS.md)。

## 事务顺序

```text
应用 SIGSTOP 并确认已停 → guest PREPARE → host 预留容量并记录 intent
  → guest DETACH → host 切换 block file、关闭旧 writer、封层登记
  → bind 完成确认 → 持久 published（guest_pending）
  → guest INSTALL → FINISH/thaw → host 记录 ack → 应用 SIGCONT
```

| 阶段 | 实现和保证 |
| --- | --- |
| PREPARE | 控制器必须先停止所有使用该实例的应用任务。内核持有 inode 引用，撤销文件支持的 PTE、清除 DAX entry，保留 MAP_PRIVATE 匿名 COW；随后 freeze_super 提交数据/元数据/journal，排空 BIO 队列并 flush upper |
| 预留 | host 按变更页数保守检查地址与记录容量，持久记录代际、旧/新文件和页索引。此时失败可 ABORT/thaw |
| DETACH | guest 关闭旧 upper 块设备 writer，保持旧 folio 供交接；之后 ABORT 被拒绝，只能向前恢复 |
| 原位封层 | QMP `blockdev-reopen` 将已有 raw 节点的 file 子节点换成新独立稀疏文件，删除旧显式 file 节点；固定 virtio-blk 设备不变。检查 QEMU 确已关闭旧 inode 的可写 fd，然后设只读、sync、登记 LayerId |
| 绑定/发布 | 只导出 upper 索引列出的完整页；VMM 在空闲 DAX 地址绑定，查询真实完成结果后才写 published。正文不搬移，旧绑定不重定向 |
| INSTALL | guest 校验事务代际、变更页集合、绑定代际/范围、LayerId 和实际 file offset；先持有新引用，再替换逻辑视图和 upper，释放旧私有 folio |
| FINISH | thaw 的元数据写入新 upper；完成 ack 后恢复应用。已有 VMA 按需重新 fault 到封层 DAX 页；下一次 store 再次 COW |

暂停应用与冻结文件系统是两个独立动作。测试用一个专属应用子进程并 `waitpid(WUNTRACED)`
确认 SIGSTOP；不先停止 vCPU。生产接入需要控制器覆盖该实例的全部任务，不能只调用 fsfreeze。
此阶段尚未提供完整 VM/进程快照恢复。

## 模块分工

- [checkpoint.c](../../linux/idax/checkpoint.c)：guest 状态机、变更索引导出、已确认绑定安装。
  不解析宿主路径、catalog 或 ext4 格式。[view.h](../../linux/idax/view.h) 只共享驱动内部状态。
- [0006 补丁](../../linux/patches/0006-idax-checkpoint.patch)：通用 DAX inode/PTE 撤销。取引用后释放
  inode 列表自旋锁，再执行可睡眠的失效操作；不把普通私有 folio 塞进 DAX XArray。
- [checkpoint.py](../../linux/qemu/checkpoint.py)：host 事务文件、固定 block 节点换 backing、绑定确认
  与运行代际发布。guest 控制器负责任务暂停和 ioctl 握手。
- [idax-control.rs](../../src/bin/idax-control.rs)：将已撤销 writer 的 upper 登记进现有 LayerCatalog，
  按逻辑页/槽位增量生成新存储视图。准备根先持久保存用于 GC 保留；它不等于可运行发布。
- [index_store.rs](../../src/index_store.rs)：共享 radix 节点的持久化，由 `view/repository/checkpoint`
  共同使用。节点 ID 是追加文件内偏移，没有内容哈希；节点先 fsync，再原子发布小根记录。

内核的私有数据路径在 prepared/detached/installed 期间拒绝访问。控制器只在完整安装后放行应用。
内核控制事务串行化；绑定引用的 MMIO 操作仍由设备锁保护。控制锁不跨 freeze、bdev 打开/关闭，
避免与文件系统/block 内部锁倒置。

## 索引、引用和恢复

`nodes.data` 保存不可变 radix 节点；每个共享 Arc 缓存其节点位置，修改页只追加其叶节点和
祖先路径。重启加载会恢复这些节点位置，所以后续小增量仍能复用历史节点。视图 JSON 只保存
`format/length/root`；A6 的 intent/published 也使用这种根。旧的完整 JSON 视图和 checkpoint
仍能读取。失败后未发布节点允许保留，当前不在 checkpoint 中压实或回收索引文件。

host 保存每轮新增绑定的恢复布局，存储视图本身只保存 LayerId/offset。VMM 重启后必须读取
授权对象、校验 inode/offset、按记录的 GPA/绑定代际重建并获得实际确认，之后才运行 guest。
测试确实启动了第二个 QEMU，从空绑定表重建后挂载最新视图；这验证设备/文件系统恢复，
**不代表恢复旧 RAM、应用 fd 或 CPU 状态**。

失败策略：

- DETACH 前可以 ABORT；旧 writer 关闭后不重新赋予旧层写权限。
- 封层后或部分绑定后失败，实例继续暂停，重建控制器并查询 QMP 实际状态，幂等补全。
- 发布后 guest 未确认，重放同代际 INSTALL/FINISH；重复 ioctl 不重复释放引用。
- 旧代际、未就绪绑定、错误 LayerId/offset 被拒绝，已安装视图不出现半更新。
- 当前 prototype 不允许并行的 host 控制器争用同一个 VM；每个 VM 的管理连接由单一事务所有者使用。

已 unlink 但 fd 仍存活的 inode 由父实例进程引用保留，文件内容和元数据一起封层。子实例使用
新 upper **正常挂载并执行 ext4 orphan/journal 恢复**，清理其没有进程引用的 orphan；不使用
`noload` 跳过恢复。这不会修改父实例层，也不自动替子实例重建父进程 fd。

## 复现与验证范围

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
bash steps/A12/test.sh                 # 三类 guest 内核，各两轮封层 + 一次 VMM 重启
bash steps/A12/test.sh basic
cargo test --test a12 -- --nocapture   # 小规模增量索引和失败发布
```

每轮复用 32MiB 稀疏 ext4，一台 1GiB/4 vCPU guest 中运行父实例、旧只读实例和两个历史子实例；
主 VM 结束后仅再启动一台恢复 VM。没有并行 VM 压力、全局缓存清理或额外镜像复制。
根盘与工具链沿用既有环境，构建均为增量。

测试同时检查：两次封层的原 inode/完整文件字节不变；QEMU 旧 writer 确已关闭；初始绑定地址和
来源不变；原 fd/VMA、匿名 COW、打开的 orphan 继续工作；父子共享新层 PFN；旧子实例保持旧值；
数据 XArray 无普通 folio；所有可写实例卸载后 e2fsck 通过。

故障包含：容量预留拒绝、prepare/abort、重复 prepare/detach/install/finish、detach 后拒绝 abort、
旧代际/未就绪绑定拒绝、封层/绑定/发布后的控制器重建，以及真实 VMM 绑定参数拒绝后的补全。
第二台 VMM 重建两次同一布局以检查幂等性，实际读取最新层字节。

## 成本边界

分别记录私有完整页写回、封层正文额外复制（0）、新增 radix 节点字节、catalog JSON 字节、
新增映射记录和 inode 扫描数。绑定记录按有效范围有界增长；不以一个固定 PCI 设备宣称管理成本恒定。
当前暂停时扫描实例 inode，guest 编译运行时 extent 表也遍历逻辑页；catalog 注册仍重写小型层注册表。
因此已消除全量**存储视图索引**重写和正文复制，但不宣称 checkpoint 总耗时严格只与修改页数有关。
私有 folio 在 INSTALL 释放；新 upper 因 thaw/journal 立即产生少量元数据页是正常现象。
