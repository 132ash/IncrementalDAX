# A4 实测结果

2026-10-19，`cargo test --offline --test a4 -- --nocapture`：3 passed，0 failed，0 ignored
（其中 process_worker 为进程测试入口）。六个子进程分别退出成功。

- 六个进程竞争同一页：输入适配器实际读取计数为 1，全部映射 inode 相同。
- 所有进程的 smaps 共享驻留字段均至少 4 KiB，证明确实共享同一宿主文件页。
- 16 线程失败后重试：未发布失败结果，成功准备仅一次。
- 释放一个 handle/mapping 后，其余映射仍可读；不同页读回各自的内容。

这里没有使用 PFN（通常需要额外权限），也没有宣称完成文件系统 DAX。
