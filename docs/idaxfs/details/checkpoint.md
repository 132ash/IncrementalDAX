# checkpoint 与恢复

checkpoint 发布一个由不可变层和持久索引组成的新视图。控制器暂停文件系统使用者，guest 内核继续写回，完成后原挂载继续运行。

## 交接顺序

| 阶段 | 工作 |
| --- | --- |
| PREPARE | 写保护并撤销文件映射，冻结 ext4，写回私有页与元数据，导出改动页 |
| 预留 | 核对回执、DAX 地址与绑定容量，持久化事务意图 |
| DETACH | 断开旧 upper 写入口，核实 QEMU 可写描述符已经退出 |
| SEAL / PUBLISH | 原 upper inode 封层，绑定有效物理区间，持久化新视图及发布记录 |
| INSTALL | 应用映射 delta，接入新 upper，将原文件映射交接到共享来源 |
| THAW / ACK | 解冻、恢复应用，并确认旧资源可释放 |

guest 和宿主都保留基础映射，仅替换发生变化的项。相邻物理槽合并为一条绑定。固定 DAX 地址窗口为 4 GiB，最多 1,024 个绑定；用户映射数组上限为 1,048,576 个 extent。extent 是一段连续的地址映射。

PREPARE 到 DETACH 之前可以中止并恢复写入。DETACH 之后按事务记录继续完成发布。控制器重启先读取持久状态，再核对实际 QEMU 绑定并幂等重放；幂等表示重复执行同一事务得到同一结果。

## 持久化顺序

活动 upper 先同步数据和 OverlayBD 索引，再发布恢复元数据。恢复状态由完整 state、布局增量和序号 fence 组成：

1. 稳定槽位覆写只推进 fence。
2. 新槽位和 DATA/ZERO 转换记录布局增量。
3. 累计增量达到当前页数（最少 256）或 64 个增量文件时，原子发布新的完整 state，再删除旧增量。
4. 重启读取 state，重放较新的增量和 fence，并与活动 index 对齐。

原子发布采用“写临时文件 → fsync → rename → fsync 目录”。封层保留完整意图，发布新 state 后遗留的旧增量按序号跳过。当前持久状态格式为 version 2，读取兼容 version 1。

内存分配失败保留脏页，后续 fsync 重试；设备 I/O 错误记录到 upper，后续同步持续返回该错误。

## 计时

checkpoint **分项合计**包含 guest 准备、导出、detach、回执安装、视图安装、解冻及宿主交接阶段。**暂停墙钟**还包含 guest/host 测试协议的等待。稳态测试先完成一轮交接，再统计后两轮每次修改 64 页的结果。

原位封层的 `body_copy_bytes=0` 描述正文复用量。延迟由写回、索引、持久化与映射交接的实际计时给出，见[结果](../RESULTS.md)。

实现：[checkpoint.c](../../linux/idax/checkpoint.c)、[overlaybd.py](../../linux/qemu/overlaybd.py)、[checkpoint.py](../../linux/qemu/checkpoint.py)、[idax-control.rs](../../src/bin/idax-control.rs)。
