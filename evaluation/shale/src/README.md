# Shale 对照实现

优先接入 [Shale-Seal 作者实现](https://arxiv.org/pdf/2612.20824#page=12)，记录源码版本和构建参数。两侧适配器与本实验专用补丁放在本目录，应用补丁和编译使用 `../.artifacts/<批次>/` 中的独立工作副本。

| 文件生命周期 | [Shale §3.2–3.4](https://arxiv.org/pdf/2612.20824#page=5) | IDAX |
| --- | --- | --- |
| 运行期写入 | 主路径使用 virtio-pmem 和 FS-DAX。KVM 按来源选择 EPT 映射，首次写已有 lower 页时向私有稀疏 upper 复制旧页。逻辑零区和已私有化范围直接写 upper。virtio-blk 是独立的兼容路径 | guest ext4 在[缓冲写](../../../idaxfs/linux/idax/native_cache.c#L891-L939)或[可写映射缺页](../../../idaxfs/linux/idax/native_cache.c#L1277-L1286)时将相应页私有化，普通脏页经块路径写回 |
| 保存与继续 | 在暂停点协调 RAM、设备状态与 upper，完成索引并原位封层。guest 文件系统沿用原生实现 | [冻结 ext4、封层、切换来源根](../../../IDAX_sandbox/src/agentenv/broker_capture.rs#L181-L256)，将[合格的干净页](../../../idaxfs/linux/idax/native_cache.c#L1412-L1468)换成来源映射，释放旧缓存。脏页、正在写回的页和被固定的页保留普通路径 |
| 后继读取 | 根据组合索引和 EPT 路由访问共享文件后备 | 改造后的 guest 文件缓存按 ext4 区间解析来源，同一 inode 可以同时包含共享区间和私有页 |

原型实验标明实现范围，系统性能结论采用完整实现。参见[独立测试计划](../tests/README.md)。
