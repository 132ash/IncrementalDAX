# A14：OverlayBD 原文件封层与驻留私有缓存

**状态：核心路径及本轮正确性修复已完成轻量验证；原计划的完整 G1～G4 验收尚未全部完成。**
更新日期：2026-10-26。未完成项逐项列在 [RESULTS.md](RESULTS.md#尚未完成的验收与实现)，不将原计划中的目标当成实测结果。

本步解决两个问题：A12 的 upper 是自行排布的裸文件，普通写入会同步提交 BIO；checkpoint 还会撤销整个文件的映射。
现在可以启用 A14 模式，让 guest 留住本轮私有页，经逻辑块地址向真实 OverlayBD 写回，封层后直接映射原 upper 中的数据。
原有 A9～A13 接口继续用于历史回归；A14 通过单独 ioctl 启用。

| 文档 | 用途 |
| --- | --- |
| [PLAN.md](PLAN.md) | 完整目标、事务顺序与尚待完成的优化 |
| [TESTING.md](TESTING.md) | 可执行命令、当前测试与最终验收目标 |
| [RESULTS.md](RESULTS.md) | 实测结果、失败修复、证据与未完成项 |

## 一页如何从私有变成共享

```text
应用修改逻辑页 L
  → guest 私有 folio P（本轮保留，fsync 不释放）
  → 整页写回逻辑设备地址 L
  → NBD 服务 → OverlayBD Hybrid upper 的 payload 槽位 H
  → flush 同时持久化数据、OverlayBD 索引和 fence
  → 原 upper 追加索引/trailer，关闭所有自有写句柄
  → 原 inode、原 payload 偏移经只读绑定提供给 DAX
  → INSTALL 恢复原有修改页映射；释放 P；父实例和子实例共享 H
```

P 和 H 是两个物理页。正常 guest→upper 写回会传输数据；“封层正文复制为 0”指封层和 DAX 接入没有另建正文副本。
OverlayBD 的容器头占 4 KiB，回执偏移已经包含该头部，不能把逻辑地址直接当成宿主文件偏移。

## 模块与边界

| 模块 | 负责什么 |
| --- | --- |
| [overlay_upper.rs](../../src/overlay_upper.rs) | Hybrid 整页写入、DATA/ZERO、稳定槽位、位置回执、背压、flush fence、封层意图和尾部恢复 |
| [runtime_layers.rs](../../src/runtime_layers.rs) | 本地 raw/zfile 层准入；只转换不合格层覆盖的页；缓存身份包含父视图，不按实例重新导出整盘 |
| [idax-overlaybd.rs](../../src/bin/idax-overlaybd.rs) | 有界 NBD 请求、独立控制 socket、active/sealed 服务重开和 epoch 轮换；不依赖 ext4 或 KVM 地址 |
| [upper.c](../../linux/idax/upper.c) | 私有 folio、容量上限、dirty 序号、普通写延迟写回及同步屏障 |
| [handoff.c](../../linux/idax/handoff.c) | 登记私有文件偏移，捕获已有映射别名，只撤销这些偏移，在 INSTALL 内恢复原来存在的映射 |
| [checkpoint.c](../../linux/idax/checkpoint.c) | freeze、detach、最终位置安装、代际切换及暂停状态下重试 |
| [overlaybd.py](../../linux/qemu/overlaybd.py) / [staging.py](../../linux/qemu/staging.py) | 服务生命周期、事务、宿主范围预热、最终回执核对和只读绑定 |
| [OverlayBD close_seal](../../../baselines/AgentENV/storage/overlaybd/src/lsmt/file/readwrite.rs) | 直接查询 upper 索引，保留 ZERO，并保持缩容后的边界裁剪，不再遍历历史合并索引 |

A14 的服务只管理当前 upper。只读历史由已有持久视图索引和 DAX 来源表解析；轮换不会重开全部 lower。
没有修改原版 `ImageFile::create_snapshot_and_restack` 的通用实现，因此不能把 A14 的行为推广成该原版接口已经消除了历史重开。

## 写回与资源限制

启用 `IDAX_RESIDENT` 后，普通写和首次 mmap COW 先更新私有页。dirty 页由一个后台 worker 每 100 ms 处理，单轮最多 64 页，使用一个 4 KiB 快照缓冲。xarray 标记单独维护 dirty 集合，游标在批次之间前进，避免热点页一直占据第一批。
`writeback_lock` 串行化后台写与同步写，I/O 期间释放页数据锁；再次写脏会增加序号，旧完成不能清除新 dirty。
FLUSH/FUA 和 fsync 仍等待实际数据及索引持久化。超过私有页预算返回 ENOSPC，不驱逐当前轮的私有页。

mmap 页同样参与后台写回。每个视图有一个 fault gate：fault 在已取得 iomap 后，持读锁直到私有 PTE 安装完毕；写回短暂持写锁，通过内核 `mapping_wrprotect_range` 保护该私有页的全部共享别名，再在页锁下复制稳定字节。释放 gate 和页锁后才等待 BIO。后续 mmap 写 fault 增加 dirty 序号；旧完成仅在序号未变时清脏。gate 不覆盖文件系统的 iomap/journal 分配与结束，也不在持有 gate 时等待存储完成。

已用实际 NBD 写回验证“旧完成延迟期间再次写脏”，直接 I/O 得到新内容；连续三次 fsync 不增加该干净 mmap 页的位置回执序号。文件系统元数据仍可能写回，因此断言检查目标页，而非整个设备的写字节数。

宿主预热默认每 50 ms 获取位置状态、合并连续 payload 范围；最多临时锁定 8 MiB。暂存 mmap 只属于宿主协调器，封层前不发布到 guest。
最终准备或预算检查失败发生在 seal 前。ACK 后释放临时映射和锁页。测试没有修改宿主内核、引导项或全局缓存设置。

## 映射交接为什么不影响旧共享页

mmap fault 时登记 `(inode, 文件页号, 私有 page)`。PREPARE 只沿这些文件偏移的映射区间树查找已经存在的 PTE，包含 fork 出来的别名。
匿名 MAP_PRIVATE 页的物理身份不同，因此保留；从未 fault 的区域不会被记录，也不会在 INSTALL 时填充。

INSTALL 使用原生 `handle_mm_fault` 在暂停窗口内重建记录过的映射，复用内核的页表、rmap 和缺页处理规则。
这不是直接移植自制 PFN/PTE 更新代码，也尚未实现 PLAN 要求的跨别名批量 TLB 同步。应用恢复前，修改页 PTE 已经指向 DAX；未修改页不被撤销。

状态 4 表示已经替换解析视图、但别名恢复尚未全部完成；此时保留旧 upper 和暂停状态，重试 INSTALL，不允许 ABORT/thaw。KASAN/KCSAN 配置下通过仅用于测试的 `handoff.restore_fail_after` 参数，在恢复一个别名后主动中断，验证此状态和重放。
ABORT 在不可逆封层之前恢复旧私有映射；这也覆盖“PREPARE→ABORT→PREPARE”场景。

## 空增量、预留与进程恢复

非空增量在 seal 前检查 DAX 范围/slot 与预热预算，并通过服务 `prepare` 预创建下一轮 upper；`activate_next` 核对其身份后切换。真正空的 delta 返回空安装表、复用原持久根和空 writer，不追加数据层、不轮换 epoch。ext4 的 thaw/journal 写入仍据实计为非空，不能只因应用没有写文件就判断为空。

服务可以重开 active upper，也能按 seal intent 的正文 EOF 重做未完成尾部；旧 epoch 一旦进入 seal 只能向前恢复。控制器在新 epoch 已激活后重试旧发布，会重新验证终态旧层，不重开旧 writer。VM 丢失时先从活动层持久索引恢复并封层，将其增量加到最后持久根，再创建新的 VM/upper，让 ext4 执行 journal/orphan 恢复。[recovery.py](recovery.py) 对 VM 和服务同时使用 SIGKILL，验证 fsync 成功后的数据。

## 如何复现

以 `incremental-dax` 为工作目录：

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
bash steps/A14/test.sh basic      # 构建、存储回归、basic + 小盘压力 + 四 VM 共享
bash steps/A14/test.sh            # 再加 KASAN/lockdep、KCSAN 定向测试
```

已有构建产物时：

```bash
cargo test --features overlaybd --test a14
python3 steps/A14/prototype.py --validation-dir steps/A14/validation/my-storage
python3 steps/A14/run.py --profile basic --validation-dir steps/A14/validation/my-fs
python3 steps/A14/run.py --profile basic --stress --validation-dir steps/A14/validation/my-stress
# SOURCE 是 my-fs/basic-summary.json 中的 work 路径：
python3 steps/A14/sharing.py SOURCE --validation-dir steps/A14/validation/my-sharing
python3 steps/A14/recovery.py SOURCE --validation-dir steps/A14/validation/my-recovery
```

`prototype.py` 是宿主存储验证，不运行 KVM；真实 KVM 由 `run.py`、`sharing.py` 和 `recovery.py` 验证。`nbd_fault.py` 仅是测试中的延迟完成转发器，存储 I/O 仍由真实 OverlayBD 执行。
默认文件系统为 32 MiB，单 VM 为 1 GiB / 4 vCPU；四 VM 测试仅用于跨实例物理共享，关闭 QEMU KSM。
仅 PFN 观测复用已有 `sudo -n` 只读 helper。大盘、工作盘、socket 和临时目录都与本次运行隔离。

文件系统快照可能包含父实例尚未关闭的 orphan inode。独立 OverlayBD reader 的导出文件先在另一台 guest 中挂载恢复，卸载后再执行 `e2fsck -fn`；不能把未恢复快照直接 fsck 的 orphan 报告当作已卸载文件系统损坏。
