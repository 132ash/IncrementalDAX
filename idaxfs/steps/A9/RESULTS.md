# A9 验证结果

日期：2026-10-22（Asia/Shanghai）。实现、复现命令和验收范围见 [README.md](README.md)。

**A9 的只读分层 DAX 功能已通过完整验收。** 最终 `bash steps/A9/test.sh` 返回 0：
A1–A9/OverlayBD 回归通过；basic、KASAN、常规 KCSAN 各运行两台 KVM guest，全部通过。
之后补充封层字节计量及控制器重连后的代际查询，三类双 VM 再次全部通过，basic 同时通过压力测试。另有一次 KCSAN 竞争报告尚未解决，失败日志保留，见下文；不能把最终复测通过解释为不存在数据竞争。

## 验收与原始证据

| 项目 | 实际结果 | 记录 |
| --- | --- | --- |
| Rust 全量回归 | 25 个顶层测试通过，包含 3 个新增 A9 测试和真实 OverlayBD 输入；子进程子测试也通过 | [core-regression.log](validation/core-regression.log) |
| basic 双 VM | 目录/权限/链接/稀疏文件、混合来源字节、共享 PTE、追加绑定、写保护、卸载/GC、自然回收均通过 | [宿主记录](validation/basic-host.log)、[主 guest](validation/basic-main.log)、[另一 guest](validation/basic-peer.log) |
| KASAN 双 VM | 同样的功能/并发/生命周期检查通过，无 KASAN、锁或内核 WARNING | [宿主记录](validation/kasan-host.log)、[主 guest](validation/kasan-main.log) |
| 常规 KCSAN 双 VM | 最终轮通过，无 KCSAN 或内核 WARNING；此前一次失败另存 | [宿主记录](validation/kcsan-host.log)、[主 guest](validation/kcsan-main.log) |
| 原生 ext4 环境回归 | 修改后的 basic guest 内核通过原有 DAX、fsx、fsstress、generic/001 和 HTTP 环境测试 | [environment-basic.log](validation/environment-basic.log) |
| 配置 | 三个内核均有 IDAX、FS_DAX、ZONE_DEVICE；诊断配置分别启用 KASAN/lockdep 和 KCSAN | [kernel-options.txt](validation/kernel-options.txt) |

Cargo 输出中有既有 OverlayBD 依赖的 unused/dead-code 警告；没有因此修改基线依赖。
`cargo fmt --check`、Python 语法检查、shell 语法检查和 源码/文档空白检查通过；原始串口日志和补丁上下文保留原格式。

## 这些结果证明了什么

1. **数据确实来自分层视图。** 初始挂载就同时使用基础镜像和 A6 封层；同一文件还包含真实
   LZ4 zfile 准备页、512B 跨来源组合页、尾页补零。逻辑设备最后一个已确认空闲块显式映射为零页。
   没有为任一实例生成合并的 ext4 数据镜像。
2. **共享不是复用同一 inode。** 同 guest 的两个挂载具有不同 `st_dev`；8 个数据页的用户
   PTE PFN 分别相同，文件 xarray 均有 8 个 DAX 条目、0 个普通数据 folio。
   共享页计数从两个挂载的 2，经过第三个挂载加入和卸载，正确下降到 1。
3. **走了实际 DAX。** 最终 basic 的 ftrace 记录 7 次 `dax_iomap_rw`、3297 次
   `dax_iomap_fault`；KASAN/KCSAN 分别为 7/3298、7/3297。主测试明确比较了 98304 字节的 payload read，
   并反复比较 mmap 内容。文件数据 folio 计数始终为零；允许 ext4 元数据 BIO 缓存。
4. **VM 运行后新增独立文件。** 初始 8 个绑定，追加封层后为 9 个，只新增 4096 字节。
   旧绑定的 LayerId、device/inode、文件偏移、地址、长度和 generation 逐项不变；旧 fd/VMA
   继续读旧内容，新挂载读取新页。[前后绑定](validation/basic-bindings-before.json) /
   [追加后的绑定](validation/basic-bindings-after.json) 可以逐项核对。
5. **KVM 拓扑稳定且只读。** 日志显示数据 aperture 的 `flags=0x2`（KVM_MEM_READONLY）。
   本次 q35 有普通与 SMM 两个地址空间的 slot：2 和 65537；追加期间 slot trace 完全不变。
   [KVM 原始记录](validation/basic-main-kvm.log) 中，设备容量始终为 `0x10000000`。
6. **写和非法范围被隔离。** 文件/block/可写 MAP_SHARED 被拒绝；guest root 绕过文件系统
   直接写设备地址，数据保持不变；未绑定区间读零、写后仍为零。MAP_PRIVATE 只改变匿名页。
   真实 QEMU 拒绝未对齐、EOF 外、地址重叠、旧 writable fd、过期 generation 等请求。
   宿主控制器还验证了授权范围、资源耗尽和第二个 bind 失败时的回滚。
7. **释放顺序有效。** 活跃挂载/VMA 阻止 destroy，guest 引用阻止 unbind。关闭 fd 后 mmap
   继续读；四个子进程共执行 400 轮 mmap；完整挂载/映射/卸载再重复 8 轮。
   主 VM 解绑后，另一 VM 仍能读取原层。监控连接断开重连后，设备持有的 fd/lease 仍有效。
   删除持久 roots 并执行 GC 时，所有导出对象仍存在；最后的设备引用退出后才能删除 catalog/cache 条目。

## 自然回收和资源成本

压力仅施加于本次两个 QEMU 所在的 cgroup。96 MiB 压力进程超过 `memory.high`，
触发普通回收；没有执行全局 drop_caches，也没有在压力阶段调用 madvise 来人为清除映射。
启动前的 fadvise 仅用于让尚未被 VM 读取的准备缓存退出，使首次读取产生的内存记账归属测试 cgroup。

| 指标 | 最终 basic 实测 |
| --- | --- |
| 回收扫描 / 成功回收页计数增量 | pgscan +3876；pgsteal +426；OOM 0 |
| 主 VM 的层文件映射 RSS | 压力前 244 KiB → 压力后 4 KiB → 原视图重新读取后 248 KiB |
| 另一 VM 的层文件映射 RSS | 压力前 268 KiB → 压力后 4 KiB；随后独立读取断言通过 |
| 只读共享驻留 | 两个 QEMU 的 smaps 都有 Shared_Clean，且 Locked=0 |
| DAX 地址容量 / 追加后未用地址 | 268435456 / 234876928 字节 |
| 宿主层文件 VMA | 初始 8；新封层增加 1；没有按页新增 PCI 设备或 KVM slot |
| guest 页描述 | 65536 个 `struct page`，本配置合计 4194304 字节 |
| 实际映射文件 | 32 MiB 稀疏基础文件 + 6 个独立 4 KiB 对象；合计分配 4390912 字节磁盘块 |
| 封层前/后私有页、COW 读取 | 每次 1 → 0 页；全页覆盖的 COW 读取均为 0 字节 |
| 写入 upper 数据 | 每次 4096 字节；封层保留同一 inode |
| published view 索引写入 | 首次 1137423 字节，第二次 1137417 字节 |
| prepared view 索引写入 | 首次 1137224 字节，第二次 1137218 字节 |
| 封层正文搬运 | 两次封层均保持原 upper inode/正文偏移；额外正文复制为 0 |

依据：[压力计数](validation/basic-pressure.json)、[压力前](validation/basic-host-residency.json)、
[回收后](validation/basic-host-reclaimed.json)、[重新读取后](validation/basic-host-refaulted.json)、
[映射文件磁盘占用](validation/basic-backing-files.json)。RSS/PSS 是这些对象的局部观测，不是整机“共享率”。
磁盘占用表不包含工具根盘、原始压缩容器和 JSON 索引；基础层在当前导出范围中有 20 KiB 未被映射，
两个单页封层没有失效正文。保留的原始 fixture 文件名仍归测试现场所有，GC 记录不代表删除所有外部输入副本。

| 阶段 | basic | KASAN | KCSAN |
| --- | ---: | ---: | ---: |
| 数据集生成及首次全视图导出 | 11.143 s | 12.260 s | 11.130 s |
| 首次设备绑定 | 26.893 ms | 28.400 ms | 29.876 ms |
| 第二次封层及全视图导出 | 14.271 s | 15.983 s | 14.237 s |
| 第二次设备绑定 | 5.598 ms | 5.229 ms | 3.448 ms |
| 整套双 VM 测试 | 36.025 s | 32.880 s | 31.657 s |

精确值见各配置的 [basic](validation/basic-summary.json)、[KASAN](validation/kasan-summary.json)、
[KCSAN](validation/kcsan-summary.json) summary。basic 额外包含压力测试；这些单次时间不用于比较
sanitizer 性能。A9 导出仍遍历全视图，A6 仍写完整 JSON 索引，所以封层/导出的秒级成本远高于
新增设备绑定的毫秒级成本。上述索引字节数是 `write_json` 写入的完整 publication/prepared view 长度，
不包含事务 intent、catalog 更新或宿主文件系统 journal；并非总物理 I/O 计数。不能将这里的绑定耗时称为完整 checkpoint 延迟。

## 失败、修正与未解决项

**已修正：共享计数残留。** 首轮重复挂载测试发现，最终解除普通关联后 `folio->index`
残留非零，而该字段与 `share` 复用；再次以 shared iomap 建立映射时被误识别为已有共享引用。
测试直接观察到只有一个挂载却得到 share=2。[失败记录](validation/initial-stale-share.log) 已保留。
补丁在最终释放时清零 share，并用跨 inode 的归属锁保护共享计数；最终三类内核的重复卸载测试均通过。

**未解决：一次 KCSAN 工作集竞争报告。** 一次完整运行在子进程退出时报告
`folio_mark_accessed / workingset_activation` 对页标志的竞争，[完整失败日志](validation/kcsan-workingset-initial.log)
已保留。调用栈经过 `unmap_page_range → exit_mmap`，没有 `idax` 或 `fs/dax` 帧；这只是定位线索，
不是与 A9 无关或已解决的证明。之后独立 KCSAN 复测、完整脚本及最终代际查询补充测试中的 KCSAN 均通过。
没有过滤该诊断、关闭 KCSAN、降低并发或修改工作集代码来规避它；该次失败不计为 PASS。

本步不宣称 A10–A13 已完成，不支持迁移/热移除/硬件 poison 恢复，也未实现同一挂载的在线视图切换。
后续扩大负载或接入可写路径时，必须继续保留 KCSAN 的失败判定和上述未解决记录。
