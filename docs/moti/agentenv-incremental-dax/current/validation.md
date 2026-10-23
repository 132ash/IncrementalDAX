# 本次审查：修复、测试与结论

审查日期：**2026-10-24**。范围是 `incremental-dax` 的 A1～A13 存储核心、guest ext4/DAX 接入、QEMU 绑定与控制器；不包含 AgentENV 集成开发。

**结论：统一只读层 DAX、按页 COW 和原位增量封层的核心路径成立。本次修复了五类问题，补充测试后功能验证通过，但扩展 KCSAN 检查未全部通过，因此不能认定“无 bug”。** 零正文复制已经有证据；后续性能优化及成对测量见 [性能与验证记录](../../../incremental-dax/performance/README.md)，完整 AgentENV 端到端性能尚未验证。

## 发现并修复的问题

| 问题 | 影响 | 修复与回归 |
| --- | --- | --- |
| 用实例目录名生成封层来源身份 | 删除再创建同名实例目录时，新数据可能被当成旧层，读回旧字节 | 改为 store 持久分配单调编号；A6 重建同名目录，检查新旧字节与身份不同。宿主封层工具也不再依赖可复用的 inode 号生成来源身份 |
| 无修改的首次 seal 没有发布恢复根 | seal 返回成功，进程退出后 `Instance::recover` 却找不到 checkpoint | 复用原数据视图，同时保存恢复根和空 upper 位置；A6 验证首次空 checkpoint 重新打开 |
| Rust upper 短写失败后仍可读取和封层 | 已覆盖半页、随后报错时，可能发布混合的新旧字节 | 私有层进入错误状态，禁止继续读、写、flush、seal；A5 用独立子进程限制文件写入长度，真正制造半页写入后失败 |
| 后台准备缓存失败任务 | 旧失败 ticket 仍存活时，新请求一直复用错误，无法重试 | 完成失败任务时释放合并键及队列槽；旧 ticket 保留错误，新 ticket 可重新读取源；A13 验证第一次失败、第二次成功且源读取恰好两次 |
| 宿主封层登记与获取引用之间存在 GC 空窗 | 并发回收可能删掉刚登记、尚未被持有的新层 | 新层登记与取得 lease 放在同一生命周期保护范围；A1 并发执行 64 次登记与 GC，验证返回对象始终可读 |

前四项均保留了新增测试在修复前失败的日志；GC 项通过代码审查定位并增加并发回归。这里的写错误处理选择明确报错，不能据此声称支持恢复未完成的私有写入。

## 这次实际跑了什么

所有 guest 测试使用真实 KVM、定制 QEMU 和项目 guest 内核。修复与测试结果保存在 [本次结果目录](../../../incremental-dax/results/audit/README.md)，历史 A1～A13 结果不被覆盖。

| 检查 | 本次结果 | 证明什么 |
| --- | --- | --- |
| 完整 Rust + OverlayBD 回归 | **36 个顶层测试条目通过**，包含多进程助手测试，无 ignored | 字节/身份模型、持久索引、COW、封层、引用回收、真实压缩输入及队列 |
| 连续生命周期组合 | **32 轮通过**，期间产生 4 个独立分支 | 重叠写入/清零、空 seal、尾页、重开、GC 与分叉可以组合；未修改页身份保持 |
| A9 basic，双 VM + 隔离内存压力 | **通过** | 真实 DAX 路径、跨 VM 同对象共享、追加绑定与回收后重读 |
| A10 basic | **通过** | 普通文件操作与 block ext4 对照一致；私有写回、容量/IO 错误、卸载重挂与 e2fsck |
| 扩展 A11 basic、KASAN + lockdep | **通过** | 混合 mmap 一致性与生命周期；每套 3 个种子共 6,000 次 fsx 操作、4 进程各 500 次 fsstress、e2fsck |
| 扩展 A11 默认 KCSAN | **失败，保留诊断** | 文件字节断言和 e2fsck 完成，但出现内核竞争报告，不能按通过计 |
| A12 basic、KASAN、KCSAN | **三套通过** | 两轮真实 checkpoint；原 fd/VMA、匿名 COW、unlink 文件、父子共享、故障重放及新 QEMU 重建文件视图 |
| A13 basic、KASAN、KCSAN | **三套通过** | 跨 VM 准备合并、乱序完成、旧代际拒绝、写隔离、错误传播与就绪后 checkpoint；basic 另含自然回收 |

另通过 Rust 格式、Python 编译、shell 语法、文档相对链接和差异空白检查。可选 Clippy 未执行：项目工具链未安装该组件，未计为通过。

fsx/fsstress 此前只用于原生 ext4 的环境验证。本次把它们加入 A11 的实际增量 DAX 挂载，显著扩大了 mmap、截断、打洞、空间操作与目录操作组合的覆盖。fsx 会自行禁用文件系统不支持的可选操作，日志保留了这些跳过；不能理解为全部 xfstests 已通过。fsstress 是并发压力测试，字节正确性的主要依据仍是 fsx 的模型检查和定向断言。

## KCSAN 的失败怎样理解

默认 A11 扩展压力测试出现 `_find_next_bit` 竞争报告。根据本次内核的 `System.map`，报告地址对应调度器 `nohz` 对象中的 idle CPU 位图；目前没有足够的调用栈信息将其归因到新增 IDAX 代码。

另做了两项诊断实验，结果同样作为失败保存：

- 使用相同工具在**普通 block ext4** 上运行，出现 `ext4_ext_map_blocks / jbd2_journal_commit_transaction` 竞争。它是另一条诊断，不是对上一条位图报告的复现。
- 在增量 DAX 测试中追加 `nohz=off`，文件功能检查完成，但启动阶段出现 `ps2_do_sendbyte / ps2_interrupt` 竞争，整轮仍判失败。

这些现象说明验证内核本身也有诊断噪声或待调查问题，不能凭此断言新增文件系统有数据损坏，也不能把报告忽略后宣称 KCSAN 全通过。本次没有关闭 KCSAN、过滤这些错误或修改无充分证据的调度器/驱动代码。现有失败的准确根因与处理仍未收敛。

## 对“完成设想”和“测试充分”的判断

已验证的关键性质是：初始层与新封层统一 DAX；一页修改只私有化相关页；未修改数据保留身份；父子写隔离；父实例原挂载继续；后台迟到结果不覆盖新写入；保存、重开与引用回收正确配合。

审查时两轮 checkpoint 的正文额外复制都是 **0 B**。随后已将运行时映射改为按修改页更新、将新层物理范围合并批量绑定，并优化 checkpoint 写回和持久索引读取。现有 [性能矩阵](../../../incremental-dax/performance/optimization/RESULTS.md) 覆盖 32/128 MiB 设备、8/64/256 个应用修改页和分散写入；不是 moti 工作负载的完整端到端比较。1,024 条绑定记录和 256 MiB 地址窗口限制仍存在，但记录数不再逐修改页增长。**机制与局部优化已有证据，目标规模下完整系统的收益仍需区分测量口径。**

测试已能支持当前小规模独立文件系统的机制判断，仍不足以覆盖全部 POSIX 操作、完整 xfstests、长期并发/资源耗尽、真实断电和任意应用的完整 VM 恢复。背景页未就绪时仍要求应用处理 `EAGAIN/SIGBUS`。这些边界直接影响当前能否用于实际任务，不把它们扩展成未实现功能的路线清单。

## 后续性能优化验证

上表与 KCSAN 段落保留原审查结果，不用后来的通过覆盖历史失败。增量映射、批量绑定、合并写回和索引读取改动的新增回归、真实 guest 验证及原始日志见 [独立验证记录](../../../incremental-dax/performance/optimization/VALIDATION.md)。

另已完成 14 对真实 DAX/OverlayBD guest 实验，共 84 次文件系统 checkpoint，以及四台不同层视图 VM 的全部文件页宿主 PFN/COW 检查；结果见 [对照报告](../../../incremental-dax/performance/comparison/README.md)。该实验补齐文件系统级比较，没有将其等同于完整 AgentENV VM checkpoint。

## 如何复现

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
cargo test --features overlaybd

# 构建并运行 A9～A13；每套结果保存到新的目录，失败后继续收集其他套件。
bash tests/audit.sh basic kasan kcsan

# 额外启用 A9/A13 basic 的短时隔离 cgroup 内存压力，需要已有 sudo -n 权限。
IDAX_AUDIT_PRESSURE=1 bash tests/audit.sh basic
```

已有构建产物时，可单独执行 `python3 steps/A11/run.py --profile basic --validation-dir results/my-a11`。普通 block 对照使用 `--reference`；额外 guest 启动参数使用 `--kernel-append`。两者都会记录在摘要中，不替代默认配置验收。
