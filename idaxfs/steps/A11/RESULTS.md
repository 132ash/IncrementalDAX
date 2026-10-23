# A11 验证结果

2026-10-23，当前独立 guest 内核与 KVM 上完成。所有功能断言和诊断检查均通过。

| 验证 | 结果与记录 |
| --- | --- |
| basic | PASS，13.26 s：[摘要](validation/basic-summary.json)、[串口](validation/basic-main.log) |
| KASAN + lockdep | PASS，14.84 s：[摘要](validation/kasan-summary.json)、[串口](validation/kasan-main.log) |
| KCSAN | PASS，16.76 s：[摘要](validation/kcsan-summary.json)、[串口](validation/kcsan-main.log) |
| A10 普通 I/O 回归 | PASS，包括真实块错误、容量不足、64 次随机操作和 e2fsck：[记录](validation/a10-host.log) |
| 源码准备 | 从 upstream 重放补丁，连续两次 prepare 成功；Python 编译、shell 语法和 git diff 空白检查通过 |

三套均观察到：8 页中只有第二页因首次 mmap store 私有化；lower 补齐量 4096B；
同一文件多个 VMA 的私有 PFN 相同，另一实例仍保持原共享 PFN 和原字节；
目标 inode 普通数据 folio 数为 0。宿主在第二次 store/msync 后读取 upper 槽位，
直接与预期完整页比较相同。6 个共享后端对象整轮前后字节不变。

每套完成同页两个进程共 64 次 mmap/pwrite、24 次并发 truncate/扩展、整页/部分打洞、
hole 首次写 fault、EOF SIGBUS、尾页清零、两种来源的匿名 COW、同文件 mmap 作 pwrite
输入、unlink 后存活 fd/VMA，以及销毁一方后另一挂载继续读取。
`dax_hybrid_fault/idax_private_page/dax_iomap_rw` 三个入口均由 ftrace 实际观察到。
没有 WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断。

开发中首次多 VMA 检查暴露了 stock `dax_insert_entry` 对 IOMAP_F_SHARED 的无条件 PTE
替换；现在对同源的不可变读 entry 保留已有 PTE，来源改变仍撤销。另补上测试 guest 的
`/dev/shm`，以支持 Python 多进程屏障。以上失败未计入通过记录。

这些是短小功能/竞争回归，不是性能基准或无竞争的形式证明。可写映射过的私有页每次 flush
仍会完整写回，私有 folio 仍保留至视图销毁；A12 负责在封层切换后撤销和释放它们。
未测试完整 VM 快照、断电或长期 GUP pin 的恢复。
