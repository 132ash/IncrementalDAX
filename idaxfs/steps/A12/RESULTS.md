# A12 验证结果

2026-10-23，在固定设备拓扑的实际 KVM guest 上验证，三套最终测试均通过。

| 配置 | 结果 | 证据 |
| --- | --- | --- |
| basic | PASS，15.72 s | [摘要](validation/basic-summary.json)、[主 VM](validation/basic-main.log)、[恢复 VM](validation/basic-restart.log) |
| kasan | PASS，18.22 s | [摘要](validation/kasan-summary.json)、[主 VM](validation/kasan-main.log)、[恢复 VM](validation/kasan-restart.log) |
| kcsan | PASS，19.16 s | [摘要](validation/kcsan-summary.json)、[主 VM](validation/kcsan-main.log)、[恢复 VM](validation/kcsan-restart.log) |

另通过全部 Rust 测试（含 OverlayBD 和新增 A12 索引测试）：[日志](validation/core-regression.log)。
A11 basic mmap 回归通过：[记录](validation/a11-host.log)。Python 编译、shell 语法、cargo fmt，
以及源码/文档空白检查通过（统一补丁文件的上下文空格按补丁格式保留）。

## 两轮交接的证据

三套结果相同：首次封层 17 个私有逻辑页，第二次 8 页；数据和 ext4 元数据/journal 一起封层。
每次扫描 3 个存活 regular inode。初始绑定的 GPA、LayerId、宿主 inode 和偏移保持稳定。

| 成本 | checkpoint 1 | checkpoint 2 |
| --- | ---: | ---: |
| 封层文件实际分配空间 | 69632 B | 32768 B |
| 新 radix 节点追加量 | 5853 B | 4478 B |
| 封层后正文额外复制 | 0 | 0 |
| 当前 VMM 绑定记录总数 | 25 | 33 |
| DAX 设备数量 | 1 | 1 |

upper 逻辑容量仍是 32MiB 稀疏文件。每轮前后的完整文件直接比较相同，inode 未变，且 QEMU
旧可写 fd 已关闭。catalog 注册表的实际字节数另记在摘要的 `catalog_bytes`；运行时合并表和
inode 扫描仍有全视图成本，不把以上数字宣称为整体 O(增量) 的暂停时间。

应用 child 的原 fd/VMA/inode 跨两轮继续使用；第二轮新写入走新 upper；匿名 MAP_PRIVATE
修改保留。父与对应子实例的封层数据 PFN 相同，第一个子实例在第二轮后仍保持第一轮值。
打开的 unlink 文件在父实例继续读写；两个子挂载正常执行 orphan 恢复，路径不存在且卸载后
各自 e2fsck 通过。旧只读实例全程保持原字节。目标文件的数据 XArray 普通 folio 数为 0。

## 故障与恢复

通过容量预留拒绝、prepare/abort、重复控制请求、detach 后拒绝回退，以及旧代际/未就绪绑定拒绝。
每轮在 after-seal、after-bind、after-publish 三个点重新创建控制器，均查询实际 QMP 状态后收敛。
额外由 VMM 真正拒绝一次未对齐绑定，再补全同一事务；guest 不接触半发布视图。

主 VM 结束后启动全新 QEMU，其绑定表初始为空；从初始布局及每轮新增布局重新绑定两遍，确认
实际对象、偏移和代际相同后才启动 vCPU。恢复 guest 挂载最新存储视图、mmap/read 字节一致、
orphan 清理和 e2fsck 通过。这里没有恢复原应用 RAM/CPU/fd，不等同于 B 阶段 VM 快照恢复。

新增 paused-fsync 检查首次在旧实现暴露了 detach 后 flush 访问空 bdev：
[失败记录](validation/initial-detached-fsync-kcsan.log)。修正为暂停期间私有 flush/zero 返回 EBUSY，
保留这项负例后重新构建并跑完三套，最终日志无 WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断。

短小故障注入并非真实断电实验。持久节点文件允许保留未发布追加记录，暂不压实；当前不提供
长期 GUP pin 的完整冻结协议，也不支持多个 host 控制器同时争用一个 VM 的发布事务。
