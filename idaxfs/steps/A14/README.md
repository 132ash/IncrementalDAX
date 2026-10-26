# A14：OverlayBD 原文件封层与增量 DAX 映射

**状态：实现计划，待开发。** 修订日期：2026-10-26。前置工作为 A1～A13，以及 [01 轮 checkpoint 优化](../../performance/01-incremental-checkpoint/README.md)和 [02 轮 OverlayBD 对照](../../performance/02-overlaybd-comparison/README.md)。

本步实现：**本轮修改页在 guest 私有缓存中全部驻留，按写回语义写入 OverlayBD upper；checkpoint 将 upper 原文件封层，随后直接映射其中的数据页。** 基础镜像和后续层使用统一的只读来源接口。运行期提前准备层内位置与映射，暂停窗口完成最后的增量和交接。

| 文档 | 内容 |
| --- | --- |
| [完整实现计划](PLAN.md) | 运行层格式、异步准备、批量交接、原型与文件系统开发 |
| [测试与验收计划](TESTING.md) | 正确性、异步竞争、格式约束、故障恢复与开销测量 |
| [进度与结果](RESULTS.md) | 各阶段状态；开发时填入实际结果与日志 |

## 已确定的约束

- **本轮修改页全部驻留在 guest。** fsync、后台写回和内存压力均保留这些私有页，直到封层交接或实例销毁。容量不足时明确拒绝新分配。
- **OverlayBD 管理存储层。** 复用其 upper、索引、写回和原文件封层；DAX 管理只读文件范围、共享身份及 guest 映射。活动层写入经块路径，不暴露 guest 可写宿主文件窗口。
- **运行层全部未压缩、按 4 KiB 完整页布局。** 每个非零逻辑页由一个层内对齐的完整页提供。读取和 checkpoint 的解压、跨段拼页及另建 DAX 正文副本均为零。
- **旧镜像在进入运行环境前完成一次格式准备。** 压缩、远端或扇区碎片来源在需要时转换为可直接映射的 OverlayBD 层，准备结果由实例共用。转换时间、I/O 与空间单独报告。
- **普通写入先更新内存。** 后台合并写回，fsync/msync、O_SYNC/O_DSYNC 和 FLUSH/FUA 等待必要持久化。宿主采用 buffered I/O，直接复用 upper 文件缓存。
- **原文件封层，修改页批量切换。** upper 封层前后的宿主 inode 和数据偏移保持。guest 修改页从私有 folio 切到宿主文件页；未修改共享页的 PTE/GPA 保持，原 fd/VMA 继续使用。
- **位置随写回返回，映射提前准备。** 有界异步队列、按范围传输、代际校验和批量 TLB 同步降低暂停成本；发布以最终持久化和全部安装完成为准。
- 开发修改位于 guest 内核、QEMU、控制器和仓库内 OverlayBD 模块；复用 ext4，宿主内核与引导配置保持原状。

“本轮修改页”包含文件数据和块路径产生的 ext4 元数据/journal 修改。guest 常规 inode/dentry/元数据缓存照常管理；私有写缓存只保存本轮修改内容。INSTALL 完成、thaw 前私有集合为空，thaw 后的新元数据修改属于新轮。

本修订取代此前的“guest 直接写宿主页、同一物理页转只读”计划。当前路线计量正常 guest→upper 写回的数据传输；“原文件封层正文复制为零”专指 upper 成为只读层时不另造数据文件。

## 开发顺序

| 阶段 | 工作 | 进入下一阶段的条件 |
| --- | --- | --- |
| P0 | 保存旧实现、OverlayBD 基线与观测口径 | 能区分正常写回、额外复制、暂停时间和后台成本 |
| P1～P3 | 原型：整页层、位置回执、原文件封层、批量映射交接 | G1：真实 OverlayBD 与 KVM 的字节、持久化、共享及竞争检查通过 |
| F1～F3 | 接入驻留缓存、OverlayBD 设备、统一读取与异步准备 | G2：真实 ext4 读写、mmap、元数据与持久化通过 |
| F4～F5 | 增量 checkpoint、恢复、引用与资源回收 | G3：父继续、子共享、故障重放和资源回收通过 |
| T1～T3 | 定向回归、压力/sanitizer、性能对照 | G4：完成 [验收清单](TESTING.md)，归档全部结果 |

沿用 A12/A13：先完成确定性原型，再扩展真实挂载与多 VM 测试；每阶段提交可独立验证的代码和证据。

## 交付位置

开发时在本目录补齐 `test.rs`、`prototype.py`、`run.py`、`guest_test.py`、`guest_init.sh`、`test.sh`；命令约定见 [TESTING.md](TESTING.md)。实际代码放入既有 `linux/idax/`、`linux/qemu/`、`linux/patches/`、`src/` 和仓库内 OverlayBD 模块。

功能日志保存到 `steps/A14/validation/<run-id>/`，大镜像和工作盘放在忽略目录 `runtime/runs/a14-*`。开发后的性能对照使用预定的 `performance/03-resident-write-cache/`，沿用 `scripts/docs/results` 结构。
