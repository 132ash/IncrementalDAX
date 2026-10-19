# A4：宿主范围的唯一共享页

目的：多个线程/进程读取相同 LayerId/页偏移只准备一次，映射同一 inode/offset。

`sources.rs` 使用每页 flock 和最终文件原子 rename：不存在最终文件为未准备；
持锁准备者为准备中；最终文件存在为可映射。等待者睡在内核锁上。失败不发布，
锁随进程退出释放，下一次可重试。不同页使用不同锁，可独立准备。
`shared_pages.rs` 返回 PageHandle；map 消费 handle 并保存 layer lease，munmap 后才
释放引用。只提供只读切片，没有可写映射 API。layer lease 是共享 flock，后续 GC
使用排他非阻塞锁检测使用者；不存在易受进程崩溃影响的手工计数器。

运行 `bash test.sh`。16 线程竞争检查一次准备；6 个独立测试进程持有实际 MAP_SHARED
映射，同时检查相同 inode 和 /proc/self/smaps 的 Shared_Clean/Shared_Dirty。
还验证准备失败不产生最终文件、重试成功、不同页不混淆、释放一个映射不影响另一个。
process_worker 是子进程入口；直接 cargo test 时它无环境参数就返回。

这些是宿主文件共享测试，不是 Linux 文件系统 DAX 测试。
