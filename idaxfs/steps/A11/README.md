# A11：同一文件中的 DAX 与私有 mmap

本步实现计划 5.1.5 的 mmap 部分：保持挂载、inode、fd 和 VMA，未修改页走共享 DAX，
`write` 与 `MAP_SHARED` 修改都进入 A10 upper 的同一份私有 folio。
实际验证见 [RESULTS.md](RESULTS.md)。

## 实现与锁顺序

- [0005 补丁](../../linux/patches/0005-idax-hybrid-mmap.patch) 在 ext4 fault 入口按设备能力分流。
  `dax_hybrid_fault` 用 ext4 iomap 将文件页翻译为逻辑设备页，再向设备查询私有页。
  尚未私有化的读使用 stock DAX fault；私有页通过 `vmf_insert_page_mkwrite` 建立普通 RAM PTE。
  RAM folio 由 upper 单独的 XArray 持有，**从未放入 inode 的 DAX XArray**。
- [upper.c](../../linux/idax/upper.c) 提供带引用的 canonical page；首次共享写 fault 补齐整页，
  写入独立 upper 后发布。后续 mmap 与普通 I/O 指向同一个 folio，PTE 持有独立页引用。
- hybrid fault 使用 inode 的 exclusive `invalidate_lock`。`write` 先复制用户输入，再获取该锁、
  撤销目标页所有文件 PTE、同步 TLB、删除旧 DAX entry，最后更新 canonical folio。
  用户输入可来自同一 inode 的 mmap，不会在持锁时递归缺页。普通 read 的用户复制同样在 upper 锁外。
- truncate/punch 沿用 ext4 的 inode 锁、失效锁和范围撤销；部分页清零先撤销对应 PTE。
  `unmap_mapping_range(..., even_cows=0)` 保留匿名 COW；truncate 到 EOF 之后则遵循内核现有
  截断语义撤销越界页，后续 fault 返回 SIGBUS。
- `MAP_PRIVATE` 从共享 DAX 或已私有化 folio 复制到匿名页，之后由 Linux 匿名 COW 管理。
  fork 继承的共享映射仍看到文件变化；私有修改不进入 upper。
- DAX 的不可变共享 entry 在来源相同时不再因另一个 VMA 的读 fault 撤销已有 PTE。
  跨 inode 的共享归属与引用沿用 A9；来源变更仍执行原有替换流程。

`upper` 不依赖 ext4 或 VMA；DAX 通用分流只依赖设备的 `private_page/private_rw/private_flush`
接口；ext4 继续负责 extent、大小、journal 和 orphan。4KiB PTE 是本步唯一支持的映射大小；
hybrid huge fault 返回 fallback。没有按 inode 翻转 `S_DAX`。

## 写回和资源边界

直接 mmap store 无法逐次通知驱动，因此 private page 首次获得可写 PTE 后记录
`mapped_writable`。每次 upper flush 都将这些页完整写回；fsync/msync 在提交 journal 前显式
flush 私有页。**标记不会因一次 fsync 清除**，因此同一个可写 PTE 的第二次 store 仍能持久化。
普通 write 保持 A10 的同步完整页写回。并发 store 与 fsync 的语义与常规文件相同，稳定快照
需先停止写者；A12 将负责暂停与撤销 PTE。

本步 upper 的页数上限沿用 A10；私有 folio 持有到视图销毁，尚不支持压力下逐页驱逐。
文件的数据 XArray 中普通 folio 为 0，不代表整个实例没有私有数据内存。暂不实现 MAP_SYNC、
大页 COW 或用户页长期 pin 的完整 checkpoint 协议。

## 测试方法

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
bash steps/A11/test.sh                 # basic、KASAN/lockdep、KCSAN 各一次
bash steps/A11/test.sh basic           # 开发时单套完整断言
python3 linux/env/run-guest.py --suite a11 --profile basic
```

复用已有 rootfs/QEMU，一轮只启动一台 1GiB/4 vCPU guest，两个独立可写 ext4 挂载，
两个稀疏 upper；数据集沿用 A9 的混合来源 32MiB 视图。没有全局缓存清理、内容摘要或长时间压力。
`test.sh` 增量构建；原始串口、KVM 记录、摘要集中在 `validation/`。

| 测试 | 目的与通过条件 |
| --- | --- |
| 同 inode 多 VMA、两实例 | 初始共享页 PFN 相同；另一个 VMA fault 不踢掉已有 PTE |
| 首次 mmap 写 | 8 页中恰好 1 页 PRIVATE；只补齐 4096B；私有 PFN 与 lower 不同 |
| read/write/mmap | 每次改动三种访问读取相同字节；旧只读 mmap 及时失效 |
| fsync 后再 store/msync | 不依赖第二次 fault；宿主读取 upper 槽位与预期直接比较 |
| 同文件 mmap 作 pwrite 源 | 不发生失效锁递归死锁；目标字节正确 |
| MAP_PRIVATE | 从共享页和私有页分别匿名 COW；打洞和其他写不抹掉匿名修改 |
| 两进程同页写 | 32 次 mmap store 与 32 次 pwrite 操作不同字节区，均保留最后结果 |
| truncate/fault | 24 次截短/扩展与另一个进程有效页 fault/store 并行；尾页清零、越界 SIGBUS |
| hole fault、unlink | 整页打洞后 mmap 写正确分配/清零；unlink 后原 fd/VMA 继续读写 |
| 生命周期 | 卸载并销毁一方后另一方仍正确；无 WARNING、BUG、KASAN/KCSAN 或锁诊断 |

A10 测试去除了“mmap 必须失败”的旧断言，普通 I/O 断言继续保留并回归。
内核准备脚本从固定 upstream 和有序补丁重建目标文件，支持重叠补丁和重复运行；遇到不属于
已知补丁版本的本地编辑会拒绝覆盖。全部判断直接比较字节。

## 2026-10-24 扩展审查

当前入口在实际混合挂载中额外运行 3 个种子各 2,000 次 fsx、4 进程各 500 次 fsstress，并在卸载后执行 e2fsck。basic 与 KASAN/lockdep 通过；扩展 KCSAN 有未解决内核诊断，详见 [本次审查](../../../docs/agentenv-incremental-dax/current/validation.md)。历史 RESULTS 不代表这项新增压力检查全部通过。

`run.py --reference` 对普通 block ext4 执行相同压力工具，`--kernel-append` 用于记录额外 guest 启动参数的诊断运行。功能断言完成但有内核诊断时，摘要写入 FAIL，命令返回失败，不吞掉错误。
