# A13：有界后台准备与逐 VM 发布

本步实现计划 5.1.7：慢源/压缩/组合页只准备一份共享完整页，后台完成后向获准 VM 追加绑定；
任何完成消息都不能把实例已经写出的新版本切回旧来源。实际结果见 [RESULTS.md](RESULTS.md)。

## 两种“就绪”与一个发布确认

```text
不可变来源 / recipe
    ↓ 有界 PreparationQueue，同来源请求合并
共享完整页就绪（file/inode/offset + lease）
    ↓ 每台 VM 的 PublicationQueue，检查 source_key / generation
VMM 绑定成功（独立地址、只读、完成确认）
    ↓ guest IDAX_READY_PAGE 检查 view generation / token / PRIVATE
逻辑页就绪，之后 read/mmap 走 DAX
```

共享字节准备完成，不表示某台 VM 的地址已经可用；绑定完成也不表示某个实例仍接受该来源。
例如父实例完整覆盖原来尚未就绪的页，已经成为 PRIVATE；准备结果仍可供其只读兄弟和另一台
VM 使用，父实例收到旧结果返回 ESTALE，继续读取自己的新字节。

## 实现位置

| 模块 | 职责 |
| --- | --- |
| [background.rs](../../src/background.rs) | 固定 worker 数、排队/运行总数上限、按来源合并任务、ticket 的 wait/poll/cancel、错误传播 |
| [sources.rs](../../src/sources.rs) | 生成包含全部父来源/偏移的 page-relative recipe；短时间登记 recipe 工作编号；每个 recipe 独立准备锁 |
| [shared_pages.rs](../../src/shared_pages.rs) | 准备结果携带对象 lease，交给消费者时没有 GC 空窗 |
| [publication.py](../../linux/qemu/publication.py) | 每 VM 有界发布队列；核对原始 source_key、请求/当前 generation；只在 QMP 成功后标记 address_ready |
| [ready.c](../../linux/idax/ready.c) | 只向 pending 逻辑页发布已确认绑定；与 upper 写入串行化；拒绝旧 token、旧视图代际和已经 PRIVATE 的页 |
| [idax-prepare.rs](../../src/bin/idax-prepare.rs) | 测试/控制适配器：行式 JSON 请求，有限超时的本地 HTTP LayerSource，输出准备 receipt；不把网络协议放入内核 |

单一来源的任务身份等价于 `(LayerId, aligned_offset)`；组合页 key 是规范化后的全部来源、偏移、
覆盖长度及尾页长度。key 是可读 metadata 序列化，没有内容哈希。任务不含实例可写状态，
完成结果只能返回不可变字节与 lease；实际实例切换由 guest 校验。

## 队列、取消与引用

`PreparationQueue::new(store, workers, capacity)` 限制正在运行和等待运行的**不同来源任务**总数。
相同来源的多个 ticket 不占多个任务槽。worker 独立执行 `LayerSource`，等待者用条件变量或 poll，
不在持有 queue/catalog/文件系统锁时等待 source 完成。worker 不等待 fault 线程提供执行资源。

取消的单位是 ticket。最后一个等待者取消尚未运行的任务时，立即移出队列并释放来源 lease；
运行中的同步 I/O 不强制中断，可完成共享字节供其他读者使用。底层 LayerSource 必须设置有限
I/O 超时；本步 HTTP 适配器连接 5 s、读取 30 s。队列销毁会 join worker，不留下脱离所有者的
后台写入线程。完成结果由使用者持有 Arc；内部只保留 weak 索引，不永久缓存或 pin 所有结果。
调用方主动保留的结果句柄内存需单独计量，不能理解为队列容量包含任意数量的外部引用。

最后一个 queued ticket 的释放和新消费者加入使用同一队列锁，避免新消费者已加入后任务
仍被移除。worker 取出任务后即承诺执行，期间消费者数量暂时归零也不会向后来加入者发布
取消错误。并发回归以 512 轮取消/重新订阅验证该边界，并检查运行中失去所有消费者后仍可重接。

原 A3/A8 准备路径持全局 lifecycle 共享锁跨过慢读取。现在先取得该页父来源 lease，再释放
全局锁；只有注册/发布 metadata 的短操作重新取得全局锁。组合页也不在全局 recipes 锁下
读网络或解压。因此 GC 可以回收无关对象，持 lease 的来源及输出仍保留。
A8 的相关回归已改为验证“慢准备期间 GC 能完成且不收走该来源”。

## guest 如何处理尚未就绪的页

本步选择计划允许的**明确错误模式**：pending 页 `read` 返回 EAGAIN，mmap 首次访问返回 SIGBUS；
控制器启动准备任务，收到 READY 确认后再让应用重试。没有在 fault 中睡眠等待用户态、长期
block 回退或把只读零占位当成真实数据；应用也不能忽略 SIGBUS 把未准备页当作已就绪页。
透明的 fault 请求/睡眠/唤醒通道属于后续接口扩展，当前测试明确验证错误及发布后的重新访问。

pending extent 恰好一页，携带请求 token。它不持有设备范围。READY 校验视图代际、原 token、
实际绑定代际与范围，再将不可变记录放入独立 ready XArray。记录发布后不替换；普通 upper
查询始终优先。READY 与完整页 COW 共用 upper mutex，所以不会在检查 PRIVATE 后又越过并发写。
未修改来源的地址保持稳定；每个 view 的引用由销毁或 A12 交接显式释放。

A12 安装会先取得合并视图的新引用，再释放 ready 记录和旧 upper。后台源身份同时保存进
存储 ViewIndex；运行时地址并非永久身份。测试在后台就绪后再做真实 checkpoint，检查
同一 VMA 继续读取且旧 generation 的完成消息被拒绝。

## 测试与复现

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
bash steps/A13/test.sh                  # basic（含一次受控压力）、KASAN/lockdep、KCSAN
bash steps/A13/test.sh kasan             # 单套 sanitizer 验证
python3 steps/A13/run.py --profile basic # 已构建时快速功能检查，不施压
cargo test --test a13                   # 本地阻塞源、取消、队列和身份测试
```

默认 basic 仅借用已有 [pressure.py](../A9/pressure.py)，用 `sudo -n` 将这次测试的两个 QEMU
和准备进程放入专属 cgroup；增加 96MiB 临时匿名内存，触发约 8 秒的 `memory.high` 回收。
结束后释放压力进程、VM 并删除该 cgroup。不写全局 drop_caches，不对共享宿主持续施压。
若环境没有这项权限，可先运行上面的无压力命令；不得把无压力结果称为自然回收通过。

每套只启动两台 1GiB/4 vCPU guest，复用已有 32MiB ext4 数据集和工具根盘。本步仅两张远程页
参与功能检查，另一个请求返回真实 HTTP 503。全部写入和验证在本步骤的独立 runtime 目录。

| 检查 | 目的与通过条件 |
| --- | --- |
| 单次准备 | 主 VM/另一 VM 请求同页，服务端实际读取计数为 1；receipt 指向相同 inode/offset |
| 乱序 | offset 0 的请求被阻塞，offset 4096 先完成并在两台 guest 经 DAX 读取 |
| 队列界限/取消 | Rust 测试 worker=1/capacity=2，满队列拒绝新任务；取消未运行任务立即释放槽；取消一个运行中的 waiter 不影响其他人 |
| 对象与代际 | 错误 source_key、取消发布、旧 view generation、旧 token 均拒绝；精确重复 READY 幂等 |
| 私有版本 | 主实例完整覆盖 pending 页，无 lower 读取；旧结果拒绝，兄弟/另一 VM 正常安装同一共享结果 |
| 错误传播 | HTTP 503 到 ticket；真实 VMM bind 拒绝后 bytes_ready=true、address_ready=false；重试取得实际确认 |
| GC 与 checkpoint | 慢源未完成时 GC 可返回且不删来源；Rust parent 可以 seal；真实 guest 就绪后再 checkpoint，旧完成消息不能覆盖封层 |
| 共享与回收 | 两 VM 的宿主 inode/offset 一致；basic 两张准备页压力后均不驻留，重新访问不重新读取 HTTP，也不更换对象 |
| 引用生命周期 | 一 VM 解除一页绑定不破坏另一 VM；持久根/所有 VMM/ticket 释放后源对象可被 GC 收走 |

测试逐字节比较内容、检查实际 DAX 调用计数和目标 inode 的普通 folio 数。保留串口、KVM、
源请求计数、cgroup 压力记录和 JSON 摘要；任一 WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断判失败。
本地队列测试同时检查不同父来源的组合页 key 不同，慢组合页不会挡住无关 raw 页，并执行完整
A1–A12 Rust/OverlayBD 回归。额外 A12 basic 回归覆盖两轮封层及 VMM 重启。

## 当前边界

网络读取使用本地 HTTP 故障源，沿用 LayerSource 接口；没有实现生产远程鉴权、自动重试策略或
完整 overlaybd 网络服务。压缩输入继续由现有 OverlayBD adapter 解析，队列不重写解压器。
未就绪页采用明确错误模式；4KiB PTE、固定 DAX 容量、bounded binding records 的约束继续有效。
自然回收验证的是共享宿主页重新驻留；A10 upper 私有 folio 的逐页压力驱逐没有在此步实现。

2026-10-24 审查补充：失败任务完成后立即释放合并键，保留旧失败 ticket 不会阻止同来源重试。成功结果仍可由多个消费者共享；新增临时源错误回归见 `test.rs`。
