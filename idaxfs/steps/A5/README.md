# A5：完整私有页与 COW

目的：每个实例有自己的 block 文件，只复制被修改的页。

`WritableLayer` 管理紧凑的完整 4KiB 私有页和逻辑页到文件偏移的表。
`Instance` 只组合视图、SharedPageStore 和 WritableLayer。读先查私有表；
首次部分写从共享页补齐，整页覆盖跳过旧页读取；重复写复用原私有位置。
`&mut self` 保证单个实例操作串行，多个实例可独立使用。flush 对私有文件 fsync。
range zero 与写遵循同一 COW 路径，实例长度当前固定为逻辑设备容量。

运行 `bash test.sh`。测试页内、跨页、重复、整页、范围清零、越界、两实例隔离；
500 轮随机写/清零对照独立字节数组。用实际文件大小和 copied_bytes 检查只复制一页，
copied_bytes 只计首次读取旧页的 COW，不将正常的写入字节混入统计。

多页 write 不承诺事务原子性；磁盘 I/O 失败可留下部分写，与普通 block 语义相同。
本步没有 inode/page cache/mmap 写同步，也没有可写实例崩溃恢复；不可变视图恢复在 A8。
