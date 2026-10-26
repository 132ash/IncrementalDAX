# A14 进度与验证结果

2026-10-26。**核心实现和本轮发现的正确性问题已修复并通过轻量验证；完整 G1～G4 尚未全部验收。**
本页区分实际通过的用例与原计划中的扩展目标，不把功能测试耗时作为性能结论。

## 目的与实现结果

A14 将 A12 的裸 upper 替换为真实 OverlayBD Hybrid 整页层，guest 普通写先更新驻留私有 folio，后台写回后仍保留该页。
封层沿用原数据 inode 和 payload 偏移，只追加 OverlayBD 索引/trailer。宿主只读绑定直接使用原文件；INSTALL 恢复原来已有的修改页映射，再释放旧私有集合。
未修改共享 PTE、匿名 MAP_PRIVATE 和未访问区域保持原有语义。模块划分、状态顺序与复现命令见 [README](README.md)。

此次继续修复了以下未闭合问题：

| 问题 | 修复 | 验证方式 |
| --- | --- | --- |
| mmap 快照可能与用户写并发，后台跳过 mmap 页 | 视图 fault gate 排空 PTE 安装，原生 rmap 写保护全部共享别名，页锁内复制，释放锁后执行 I/O | 扣住真实 NBD 写完成，应用再次写同一 folio，fsync 后直接 I/O 得到 B |
| 旧完成可能清掉新 dirty，干净 mmap 页重复写回 | mmap 写 fault 增加序号；完成只清理相同序号；xarray dirty 标记与私有集合分开 | 三次无修改 fsync 的目标页回执不变；延迟完成不能丢失新写；PFN 仍是原私有 PFN |
| INSTALL 部分恢复后没有实测重试 | 状态 4 保留旧 upper/别名且保持暂停；只允许重放恢复 | sanitizer 内核在一个别名后注入 EINTR；读、FINISH、ABORT 被拒绝，重试成功 |
| 新 upper 在不可逆封层后才创建 | seal 前 `prepare`，切换时核对预留身份 | 提前创建与重复调用；轮换后重建控制器重放旧发布 |
| 空 delta 被当作需要创建数据层 | 复用原根及空 writer，返回空安装表 | 无新增数据文件、无 epoch 轮换，重复 commit/ACK 成功 |
| 仅验证封层快照，缺活动层崩溃恢复 | 从活动索引重开，先封层发布恢复根，再创建新 VM | fsync 后 SIGKILL VM 和服务，新 VM 与独立 reader 均读到确认的数据 |

写回只在复制快照期间保护 fault，不在等待后端 I/O 时持有 MM/fault 门。文件系统 journal/iomap 分配及结束也在门外。
普通后台每轮最多 64 页，单个 4 KiB scratch；轮转 dirty 游标避免持续重写的低地址页一直抢占第一批。

## 实际执行结果

当前工作分支为 `independent_fs`。存储实现提交为 `1b54d74`；OverlayBD 子模块从 `6c67f92` 更新到 `2998bdf`，只包含 upper-only seal 与对应回归。

环境沿用工作区：Linux **v6.19.9** 加 tracked 补丁，QEMU **v8.2.2** 加 idax 设备，KVM，32 MiB ext4；单 VM **1 GiB / 4 vCPU**。
所有镜像、socket 和日志使用独立目录；没有修改宿主内核、引导项或全局缓存策略。宿主 PFN 只使用已有只读 sudo helper 观测。

| 检查 | 结果 | 证据 |
| --- | --- | --- |
| Rust 全量 `cargo test --features overlaybd` | 42 项通过，其中 A14 5 项；子进程重复输出不重复计数 | [core.log](validation/regression/core.log) |
| OverlayBD `--no-default-features --lib lsmt::` | 105 通过，1 ignored；包含 upper-only seal 的 ZERO/缩容回归 | [overlaybd-lsmt.log](validation/regression/overlaybd-lsmt.log) |
| Python 运行表/绑定回归 | 4 项通过 | [python.log](validation/regression/python.log) |
| 宿主存储原型 | PASS：直接 I/O、背压、重启、封层、预算拒绝、空增量、20 次轮换 | [摘要](validation/final-storage/summary.json) |
| basic + 小盘压力 | PASS，35.20 s；fsx 3 × 2,000，fsstress 4 × 500 | [摘要](validation/final/basic-summary.json)、[guest](validation/final/basic-parent.log) |
| KASAN + lockdep | PASS，17.87 s；包含延迟完成与 INSTALL 中断 | [摘要](validation/final/kasan-summary.json)、[guest](validation/final/kasan-parent.log) |
| KCSAN | PASS，18.64 s；同一确定性竞争与重放 | [摘要](validation/final/kcsan-summary.json)、[guest](validation/final/kcsan-parent.log) |
| fork / mprotect 只读别名定向确认 | PASS，两个进程的已有修改页 PTE 在恢复应用前存在，匿名 COW 保留 | [guest](validation/final-alias/basic-parent.log) |
| 四 VM 共享及 COW | PASS，历史代际 `[2,3,3,3]`，KSM 关闭 | [PFN 与来源证据](validation/final-sharing/summary.json) |
| VM + 服务 SIGKILL 后恢复 | PASS，恢复活动 delta 24 页，两种读取路径均通过 fsck | [摘要](validation/final-recovery/summary.json)、[恢复 guest](validation/final-recovery/recovered-guest.log)、[独立 reader](validation/final-recovery/independent-reader.log) |
| A12 basic 兼容回归 | PASS，两轮 checkpoint、原 fd/VMA、VMM 重启 | [摘要](validation/final-a12/basic-summary.json)、[host](validation/regression/a12-host.log) |
| A13 basic 兼容回归 | PASS，异步 READY、迟到完成、两 VM 和联动 checkpoint | [摘要](validation/final-a13/basic-summary.json)、[host](validation/regression/a13-host.log) |

上述秒数是**整个测试流程**，包含 VM 启动、故障注入及验证，不是暂停时间。脚本组件已分别执行；未再重复整套 `test.sh` 包装入口。
Cargo 格式、Python 编译、shell 语法及源码/文档差异空白检查通过；原始日志和 unified patch 保留其格式。测试 VM、NBD 服务及转发器均已退出。

## 观察到的机制

- Rust 导入用例覆盖 raw、zfile、512 B 碎片和两种父视图。合格祖先复用原文件；不合格 delta 只转换其覆盖的页；加入 catalog 硬链接后缓存仍复用。原版 OverlayBD reader 逐字节对照通过。
- 同一页非 ZERO 重写保持 payload 偏移；ZERO 是显式覆盖，DATA→ZERO→DATA 增加分配代际。错误 epoch、未对齐/越界写、旧 fence 和队列满均被拒绝。
- seal intent、完整 trailer 后中断以及 23 字节未完成尾部均向前恢复；旧 upper 不重新开放写入。独立 reader 可读取封层结果。
- 三个 profile 的两轮快照分别包含 **35 / 14** 个私有逻辑页；第一轮包含 **1 个 ZERO**。每层追加的 OverlayBD 索引/trailer 为 **8,192 B**，正文复制为 **0 B**，原 inode/正文前缀保留。
- 宿主预热峰值分别为 **139,264 / 57,344 B**，低于 8 MiB 预算。`prepared_bytes` 包含连续范围扩展后的重复预热，不等于唯一数据量。暂存 mmap 在封层前不发布到 guest。
- PREPARE 本例只遍历 **1 个已登记文件页偏移**，没有扫描 superblock。历史 UAPI 字段仍名为 `scanned_inodes`；A14 下它计数登记偏移，不能误读成 inode 数或 PTE 别名数。
- INSTALL 后、thaw 前私有集合为 0；恢复应用前，已修改页 PTE 已存在且 PFN 改变，未修改页 PFN 不变，lazy VMA 仍未建立 PTE。
- 四 VM 的 32 个页观察值对应 **9 个唯一来源**：同源同 host PFN，不同历史版本分离；第四台 VM 的 GPA 整体移动 64 MiB，仍按来源共享。四个写者 COW 后得到 **4 个不同私有 host PFN**。
- 宿主 20 次固定一页 delta 的 seal/rotate，索引/trailer 均为 **8,192 B**；最后用独立 reader 合并 21 层并逐字节核对。正常活动服务没有 lower 栈，历史读取由已有持久视图解析，因此轮换不重开历史层。

快照包含父实例打开后 unlink 的 orphan 时，独立 reader 导出的 ext4 文件先在另一 guest 挂载恢复，再卸载执行 `e2fsck -fn`。
恢复前直接 fsck 的 orphan 报告不代表一个正常卸载后的文件系统损坏。独立 reader 的 raw 导出只用于测试，不进入运行或封层路径。

## 调试中发现并修复的问题

早期失败日志保留，不能与最终 PASS 混用：

1. `mapping_lock → invalidate_lock` 与 fault 的相反锁序触发 lockdep。改为冻结登记表后释放登记锁，再捕获/撤销映射；引用释放也移出锁外。最终 KASAN/lockdep 通过。
2. PREPARE→ABORT→PREPARE 时第一次撤销的 PTE 未恢复，第二次捕获为空。ABORT 现在先恢复旧私有别名再 thaw；两轮测试包含这条路径。
3. 原 upper 索引优化若直接 dump 会丢失虚拟长度裁剪语义。改为对 upper 自身做有界 lookup；增加 4,608 B 缩容与 ZERO 回归。
4. 用设备总写字节断言“干净 mmap 不重写”会把 journal 写误算为数据写。改为核对该逻辑页的位置回执/序号，保留元数据的正常写入。
5. 测试曾有 QMP 比较引用计数、过长 UNIX socket 路径、恢复前 fsck orphan 等问题，已修正为来源身份比较、短工作路径及先挂载恢复。

目录索引见 [validation/README.md](validation/README.md)。A11 历史 KCSAN 报告仍保留其原状态；本轮短测没有复现，不据此关闭此前独立报告。

## 尚未完成的验收与实现

本轮没有将目标悄悄降低为“全部通过”。以下仍阻止把原计划 G1～G4 全部标为完成：

| 范围 | 当前边界与剩余工作 |
| --- | --- |
| 映射交接优化 | 已按修改偏移捕获、原生 refault 恢复；尚无跨别名的批量 TLB 操作与提前页表资源预留。内存分配失败在 INSTALL 状态 4 向前重试 |
| 批量控制与索引开销 | 绑定会合并连续物理范围，但仍逐范围发控制请求；状态轮询返回当前完整 delta；flush 持久化完整本轮状态。尚未实现范围数组 RPC、增量 receipt cursor 和常驻 catalog 事务服务 |
| 宿主资源预留 | 已检查地址/slot、预热预算并预创建新 upper；检查不等于 KVM slot 与后续所有内核对象都已实际分配。BIND/INSTALL 的晚失败仍依靠暂停重放 |
| 完整并发/故障矩阵 | 已覆盖关键延迟完成、seal 尾部、发布/轮换/INSTALL 中断与 SIGKILL；缺真实设备 FLUSH/FUA 错误、全盘 ENOSPC/分配失败组合、长期 pin 压力、更多 truncate/fork 交错与 20 轮 guest slot/引用回收 |
| 输入与原版接口范围 | 导入接口接收已持久化的本地输入；未实现远端下载服务。优化的是 A14 服务的当前 upper，未修改通用 `ImageFile::create_snapshot_and_restack` 的历史重开行为 |
| 压力与历史全审计 | 已有小盘 fsx/fsstress、三个 sanitizer profile 和 A12/A13 basic；未重跑 A9～A13 全部三 profile，也未执行 A14 专属 cgroup 内存回收压力 |
| 第 03 轮性能 | 未执行原计划的 A14-before / after / 原版 OverlayBD 配对矩阵、消融和 EPT/TLB 计数；没有宣称暂停缩短或给出未经测量的性能收益 |

后续可直接使用本步入口补齐这些项目；原始验收标准保留在 [TESTING.md](TESTING.md) 和 [PLAN.md](PLAN.md)。
