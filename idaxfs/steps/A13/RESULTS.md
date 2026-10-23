# A13 验证结果

2026-10-23，在两台实际 KVM guest 和宿主共享准备服务上完成。

| 配置 | 结果 | 证据 |
| --- | --- | --- |
| basic | PASS，18.17 s | [摘要](validation/basic-summary.json)、[主 VM](validation/basic-main.log)、[另一 VM](validation/basic-peer.log) |
| kasan | PASS，11.13 s | [摘要](validation/kasan-summary.json)、[主 VM](validation/kasan-main.log)、[另一 VM](validation/kasan-peer.log) |
| kcsan | PASS，11.35 s | [摘要](validation/kcsan-summary.json)、[主 VM](validation/kcsan-main.log)、[另一 VM](validation/kcsan-peer.log) |

完整 Rust/OverlayBD 回归及 4 项 A13 测试通过：[日志](validation/core-regression.log)。
A12 basic 两轮 checkpoint + VMM 重启回归通过：[日志](validation/a12-host.log)。
Python 编译、shell 语法、cargo fmt 和源码/文档空白检查通过。

## 实际观察

三套 source 请求计数一致：offset 0、4096、12288 各读取 **1 次**。前两张分别为共享 R/S 页，
第三次是实际 HTTP 503 错误。准备队列 submitted=completed=3，结束 outstanding=0。
主 VM 取消了 slow 页的一个 ticket，但另一 VM 的 ticket 仍存活，因此该共享任务没有被取消；
这里 canceled=0 是“取消的任务”计数，不是“取消的消费者”计数。

- slow 请求阻塞时，fast 已完成绑定，并由两台 guest 的 DAX read/mmap 读取；GC 同时能返回。
- 主实例提前完整覆盖 slow 页，只产生自己的 PRIVATE 页、无需读取旧内容；旧结果返回 ESTALE。
  同 guest 的只读兄弟与另一 VM 正常安装同一准备结果。
- wrong source_key、取消发布、旧 view generation、旧 token 被拒绝；重复正确 READY 幂等。
- 实际 VMM 拒绝一次未对齐绑定，发布队列保持 bytes_ready=true / address_ready=false；重试成功后才发布。
- 两台 VM 的 receipt/绑定具有相同宿主 device、inode、file offset；不使用 GPA 数值来推断跨 VM 物理共享。
- 目标 inode 普通数据 folio 为 0，实际 DAX 调用计数增加。未准备页明确返回 EAGAIN / SIGBUS，
  没有把零占位或旧版本当成成功数据。
- 一 VM 销毁只读兄弟并解绑 slow 页后，另一 VM 仍能从存活 VMA 读取；所有持久根和 VMM/ticket
  释放后，GC 确实收回远程源及其准备页。

## 自然回收与联动 checkpoint

basic 额外施加一次约 8 秒的隔离 cgroup 压力，临时分配 96MiB；该 cgroup 的 pgscan 增加
3748，pgsteal 增加 308，没有 OOM kill：[压力记录](validation/basic-pressure.json)。
两张新准备页的宿主 mincore 驻留从 `[true,true]` 变为 `[false,false]`。guest 原 VMA 再次访问
字节正确、guest DAX 地址不变，宿主页重新驻留，HTTP 请求数仍各为 1。没有全局 drop_caches
或永久 pin。KASAN/KCSAN 轮次没有重复压力，不将其结果称为独立的自然回收证据。

三套均在完成准备/解绑检查后，针对主实例执行一次实际 A12 prepare/detach/bind/install/finish。
已就绪的共享 S 页保持来源，私有 W 页原位封层后变成 DAX；原 VMA/read 字节一致。再次投递旧
视图代际的 slow completion 返回 ESTALE，不能把 W 切回 R。存储根从初始异步来源身份构建，
包含全部未私有化来源，运行时 GPA 不被用作永久身份。

## 本地队列回归

新增 4 项小测试覆盖：有界队列拒绝、queued 最后一个消费者取消后立即释放槽、多个 ticket
共用同一 Arc 结果、wait 超时、错误传播、不同父来源的组合页身份、慢准备期间 GC 与独立
Instance::seal 均能完成，以及真实 OverlayBD zfile 经过后台队列解压后完整字节相同。
压缩页两个消费者只提交一次任务。A8 测试同步更新为“慢读取不阻塞全局 GC，但来源 lease
继续有效”的新契约。

最终审阅修正了 queued 任务最后一个 ticket 释放与新消费者加入之间的竞态：二者现在同锁
串行化；已被 worker 取出的任务会执行完毕，避免短暂无人订阅时误向新消费者返回取消错误。
新增 512 轮并发取消/重新订阅及运行中重新订阅检查，随后完整复跑 Rust 和三套 guest 验证。

最终主/peer guest 日志无 WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断。
这些结果是短小功能和生命周期验证，未声明透明 fault 等待、生产远程服务、私有 upper folio
压力驱逐或完整 VM 快照已实现；具体错误模式和接口限制见 [README](README.md)。
