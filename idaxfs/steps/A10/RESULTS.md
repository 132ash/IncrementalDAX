# A10 验证结果

日期：2026-10-23（Asia/Shanghai）。目的、模块设计、边界和复现命令见 [README.md](README.md)。

**A10 的普通文件读写与文件操作验收通过。** 修正两处 lockdep 问题后，
`bash steps/A10/test.sh` 返回 0；basic、KASAN/lockdep、常规 KCSAN 各运行一台 KVM guest，
执行相同的全部断言。没有新的 WARNING、BUG、KASAN/KCSAN、Oops 或锁诊断。

## 验收记录

| 项目 | 结果与证据 |
| --- | --- |
| basic | 通过：[宿主](validation/basic-host.log)、[guest](validation/basic-main.log)、[计量](validation/basic-summary.json) |
| KASAN + lockdep | 修正后通过：[宿主](validation/kasan-host.log)、[guest](validation/kasan-main.log)、[计量](validation/kasan-summary.json) |
| 常规 KCSAN | 通过：[宿主](validation/kcsan-host.log)、[guest](validation/kcsan-main.log)、[计量](validation/kcsan-summary.json) |
| A1–A9 / OverlayBD Rust | 25 个顶层测试通过，另有子进程恢复子测试：[日志](validation/core-regression.log) |
| A9 真实只读共享 | basic 双 VM 通过，包含共享映射、动态追加绑定、旧映射存活、生命周期和对象共享：[宿主](validation/a9-regression-host.log)、[摘要](validation/a9-regression/basic-summary.json) |
| 原生 ext4 环境 | basic 的 DAX read/fault、500 次 fsx 操作、fsstress、xfstests generic/001、HTTP 输入通过：[guest](validation/environment-basic.log) |
| 构建与可复现性 | 三个 guest 内核增量构建成功；补丁可从干净上游文件依次应用，结果与工作内核源码逐字节一致；prepare 重复调用通过：[源码检查](validation/source-checks.txt)、[配置](validation/kernel-options.txt) |

Python 编译、shell 语法、`cargo fmt --check` 和新增源码/文档的空白检查通过。
Rust 日志中的 unused/dead-code 警告来自既有 OverlayBD 依赖；没有为本步修改基线代码。
KCSAN 一轮未报告竞争是本次回归证据，不代表已经证明不存在其他竞争。

## 单页修改证明

三个 profile 的首个测量一致。测试在同一个 8 页文件的第 2 页偏移 37 处写入 31 字节，
随后 fsync，再由宿主直接读取 `upper-a.data` 的槽位。

| 指标 | 实测 |
| --- | --- |
| 文件数据页状态 | `[SHARED, PRIVATE, SHARED, SHARED, SHARED, SHARED, SHARED, SHARED]` |
| 私有数据页 | 1 页，而非整个 8 页文件 |
| 首次部分写读取旧内容 | 4096 字节 |
| 新数据页的逻辑设备位置 / upper 位置 | 6352896 / 4096 字节 |
| 文件 inode、原 fd、硬链接访问 | 保持同一 inode；fd 与另一名称都读取修改后的字节 |
| 另一可写实例和第三个只读实例 | 读取原字节；第三实例已经存在的 DAX mmap 不变 |
| 普通文件 XArray | 两个可写实例均为 0 个普通数据 folio、0 个 DAX 条目；私有 folio 在独立索引中 |
| upper 总私有页 | 7 页，其中目标文件数据页只有 1 页；其余是挂载/元数据/journal 写入 |
| 共享对象内容 | 整轮前后 6 个不同宿主对象逐字节相同 |

路径证据包括 `dax_iomap_rw`、`idax_private_rw` 和 `idax_submit_bio` 的 ftrace，以及
未修改页的驱动 `dax_calls > 0` 断言。三个 profile 最终分别观察到这三个入口
248、381、289 次。计数说明实际路径被执行，不单靠挂载参数或 DAX 标志推断。

## 文件操作、失败路径与写回

每轮均通过以下检查：

- 部分、跨页、完整页写，追加、稀疏创建、缩短再扩展、部分页和整页 hole punch。
- hardlink、目录 rename、覆盖 rename、unlink 后原 fd 继续读写，chmod、xattr 和目录同步。
- 同样的操作在纯 block ext4 参考盘执行，递归比较树、文件字节、权限和链接数，完全一致。
- 固定种子 64 次 write/truncate/punch，每步与内存字节模型比较；两个实例各并发写 24 次，数据和目录隔离。
- EFAULT 不改变原私有页或共享页；扩展写失败不改变 i_size；两段 iovec 的后一段不可读时返回正确短写，未写后缀保持原内容。
- 容量只有 1 页的 upper 拒绝第二页并保留第一页；完整页覆盖的旧页读取量为 0。
- dm-error 注入真实块写失败，调用返回 EIO，之后读取也返回 EIO；不读取旧 lower 冒充成功。
- upper 重复/共享接入、挂载后的接入、只读 fd、idax 直接循环后端、未对齐查询被拒绝；带 upper 的 mmap 明确拒绝。
- 第一次 fsync 后宿主 upper 的完整页与预期相同；最终所有私有逻辑页逐一与 upper 原始块读取比较相同。
- 正常卸载后 `e2fsck -fn /dev/idax0` 五阶段通过；同一 view 重挂后目录树相同。

容量不足和 dm-error 是测试主动制造的块错误，脚本捕获对应 errno 并检查后续状态。
它们与禁止出现的内核内存/锁诊断分开判定，没有过滤 sanitizer 报告。

## 成本与限制

完整 A10 工作负载结束后的三类 profile 数值一致：

| 指标 | 实例 A | 实例 B |
| --- | ---: | ---: |
| 所有私有页，含元数据与 journal | 89 | 18 |
| canonical folio 正文内存 | 356 KiB | 72 KiB |
| upper 实际分配空间 | 364544 B | 73728 B |
| upper 逻辑容量 `st_size` | 32 MiB | 32 MiB |
| 累计完整页写入 | 786432 B | 184320 B |
| 累计 lower COW 读取 | 20480 B | 4096 B |
| 后端 flush 次数 | 41 | 13 |

总私有页包含已被文件删除/截断释放、但尚未从 upper 索引回收的槽位。累计写入包含同一槽位
的重复写和元数据写，不能解释成正文复制量或封层成本。私有读写使用短期缓冲区保证用户
复制在锁外执行；表中的 folio 正文内存不包含这些瞬时缓冲、索引对象和块层元数据。
共享 aperture 及其页描述仍按 A9 的固定容量提供，没有把 upper 加入共享 DAX 地址。

包含数据集生成的单轮总时间：basic 14.934 s，KASAN 17.210 s，KCSAN 19.630 s。
这是单次功能测试时间，不是性能基准或 checkpoint 延迟。参考盘完整复制只用于测试比较，
不计入实例 upper 的共享/私有化成本。

## 发现并修正的问题

两次诊断都按失败处理，完整串口记录保留，没有以文件断言通过掩盖 lockdep 失败。

1. **控制锁与块设备打开锁顺序相反。**
   [第一次失败](validation/initial-lock-order-kasan.log) 显示 attach 在持有 `d->lock`
   时调用 `bdev_file_open_by_dev`；挂载侧则先取得 `disk->open_mutex` 再进入
   `idax_open → d->lock`。现用 `configuring` 固定 view 生命周期并阻止新访问，
   释放控制锁后打开后端，再持锁发布；关闭后端也在控制锁外执行。
2. **用户复制与 truncate 的失效锁形成依赖环。**
   [第二次失败](validation/initial-usercopy-lock-kasan.log) 显示
   `upper lock → 用户缺页/mmap_lock → invalidate_lock → upper lock`。
   现有只读 DAX 映射足以形成这个依赖，不能以可写视图暂不支持 mmap 为理由忽略。
   修正后写入先在锁外复制用户字节；私有读取先在锁内取得快照，再在锁外复制给用户。
   锁内只处理内核内存和块 I/O，未改变 lockdep 类别或屏蔽诊断。

修正后重新运行 basic、KASAN/lockdep、KCSAN 全部 A10 断言通过。A9 历史记录中另外的
严格 KCSAN VFS/lockref 诊断仍保持原有状态，本步没有将其宣称为已修复。

## 停止线

A10 完成普通文件操作；带 upper 的 mmap 一致性留待 A11。upper 索引仍是当前 view 的
内存状态，正常卸载重挂验证不等于 guest 重启、断电恢复或 checkpoint。A12 负责原位封层、
持久索引、绑定发布和恢复；私有 folio 回收也尚未实现。测试仅用新建 upper，不重新接入旧
upper 冒充恢复，不要求应用在普通 read/write 之间重开文件。

回归命令（先 `source env.sh`）：

```bash
bash steps/A10/test.sh
cargo fmt --check
cargo test --features overlaybd > steps/A10/validation/core-regression.log 2>&1
python3 steps/A9/run.py --profile basic \
    --validation-dir steps/A10/validation/a9-regression
python3 linux/env/run-guest.py --profile basic \
    --log steps/A10/validation/environment-basic.log
```
