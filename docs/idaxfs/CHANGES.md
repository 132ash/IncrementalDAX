# 当前实现要点与源码

本页按功能汇总截至 P20 的实现。状态与数据流见[总体架构](ARCHITECTURE.md)，实测结果见[实验目录](../performance/README.md)。

| 功能 | 当前做法 | 主要源码 |
| --- | --- | --- |
| 分层共享 | 不可变层与树形视图共享未修改节点，来源租约维持层文件存活 | `src/{catalog,index_store,view,repository,sources}.rs` |
| 稳定持久槽 | 首次修改建立物理槽，重复写、全零写及 discard 复用槽；布局版本与数据序号分开 | `src/overlay_upper.rs` |
| 待用页 | 提前取得池页引用，准备描述符、文件登记及索引位置；消费、取消、封存分别记账 | `linux/idax/{pool,upper,idax}.c`、`uapi.h` |
| 首次转换 | 初始化内容后发布私有状态，直接激活登记并原位更新 DAX 索引 | `linux/idax/{upper,handoff}.c`、补丁 `0030`、`0032` |
| 页表维护 | 最多 64 页共用 VMA 遍历，按区间刷新 TLB，刷新后释放旧引用 | 补丁 `0031`、`0032` |
| 文件热访问 | 文件偏移缓存、每 CPU 提示、单页快路径；分片锁协调并发访问 | `linux/idax/upper.c` |
| 写回与同步 | 有界 BIO 在途窗口、修改序号、持久屏障、共享后台写出队列 | `linux/idax/upper.c`、`src/overlay_upper.rs` |
| 块传输 | NBD 与 ublk 复用同一存储、同步和恢复实现 | `src/bin/idax-overlaybd.rs`、`support/ublk.rs` |
| 增量发布 | 64 页 chunk、候选根预写、常驻发布器和 64 KiB 元数据缓冲 | `src/{prepared,publication,durable}.rs` |
| 运行期登记 | 成员增量、文件事件唤醒、范围确认、提前创建 Q | `linux/qemu/{staging,memory_members,memory_checkpoint}.py` |
| 同页封存 | 写保护、保留 guest/KVM 映射、切换来源与 upper | `linux/idax/checkpoint.c`、`linux/qemu/`、`linux/host-kvm/` |
| memory 保存 | 发布内存根后恢复应用；后台保存、双确认、依赖同步和重试 | `src/bin/support/memory_save.rs` |
| 生命周期 | 同步清理索引、登记与页所有权，保留外部持页及旧快照 | `linux/idax/{handoff,upper}.c` |

VMA 是进程的虚拟地址区间；BIO 是内核块 I/O 请求；TLB 是 CPU 地址翻译缓存。接口、引用和锁顺序分别见[准备对象](details/prepared-pages.md)、[DAX 转换](details/dax-transition.md)、[回收与封存](details/write-lifecycle.md)。

## 源码和文档布局

运行实现位于 `src/` 与 `linux/`，正确性测试位于 `tests/`，实验入口统一位于 `benchmarks/experiments/`。Cargo 的范围发布和元数据写入示例也放在该目录。`performance/` 保存当前配置、结果、证据与补测计划。

旧阶段目录的脚本依赖已合并到稳定入口。历史设计及实验可从整理前提交 `754ece0` 查看；当前文档按功能维护。
