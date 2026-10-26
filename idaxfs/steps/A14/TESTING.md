# A14 测试与验收计划

**状态：已提供可执行入口并完成定向测试；下列 G1～G4 表格仍是最终验收目标，不代表逐项通过。** 测试对应最新的“guest 驻留写缓存 → OverlayBD 原文件封层 → 只读层增量 DAX”方案。实际执行记录及未覆盖项见 [RESULTS.md](RESULTS.md)。

## 1. 入口与环境

沿用 A12/A13：test.sh 增量准备 guest 补丁、构建 QEMU 和 basic/kasan/kcsan 内核、运行 Rust 回归，再串行运行真实 guest。另运行本次修改涉及的 OverlayBD 模块回归。每次使用独立工作盘和 validation 目录，保留成功与失败记录。

| 当前文件 | 职责 |
| --- | --- |
| test.rs | 导入布局、来源/回执模型、代际、引用和持久化事务；注册 Cargo a14 test target |
| prototype.py | 真实 OverlayBD/NBD 完整页层、回执/flush、直接 I/O 和服务重开（宿主侧） |
| run.py | 真实 ext4、两轮 checkpoint、控制器中断重放、原 PTE 恢复、独立读取与 fsck |
| sharing.py | 四个历史视图子 VM、宿主 PFN 共享、独立 COW |
| recovery.py | fsync 后 SIGKILL VM/服务、活动层恢复封层、全新 VM 与独立 OverlayBD reader 重挂载 |
| nbd_fault.py | 测试专用 NBD 转发器，扣住一笔已完成写的响应，让 guest 确定性地再次写脏 |
| guest_test.py / guest_init.sh | 文件操作、dirty 竞争、已有 PTE、checkpoint 和逐字节校验 |
| test.sh | 构建、三个 profile、依赖回归；已接入 tests/audit.sh |

可执行命令接口（以 incremental-dax 为工作目录）：

~~~bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
cargo test --features overlaybd --test a14 -- --nocapture
python3 steps/A14/prototype.py --profile basic --validation-dir steps/A14/validation/my-prototype
python3 steps/A14/run.py --profile basic --validation-dir steps/A14/validation/my-filesystem
bash steps/A14/test.sh basic
bash steps/A14/test.sh                  # basic、KASAN/lockdep、KCSAN
bash tests/audit.sh basic kasan kcsan   # 覆盖 A9～A14；四 VM 共享与压力由 A14/test.sh 单独运行
~~~

默认使用 32 MiB ext4、1 GiB/4 vCPU guest。宿主原型不启动 VM；文件系统流程先运行主 VM，再运行独立读取 VM。完整共享检查四个不同视图子实例，全部使用真实 KVM。当前日志中的整个测试耗时含启动和故障注入，不能作为性能样本。

本次实际压力是测试盘内的 fsx/fsstress；尚未执行 A14 专属 cgroup 回收压力。后续内存压力应使用本次进程专属 cgroup，分别验证私有页驻留、upper 临时驻留和历史只读页回收，不能把 fsx/fsstress 当成内存压力结果。

当前新增的确定性闭环：

- 同页 mmap A 写回响应被扣住 → 应用写 B → 放行旧完成 → fsync → 对齐直接 I/O 读到 B。
- 三次无修改 fsync 不增加目标数据页的写入序号；fork 的只读共享别名跨两轮 INSTALL 已有 PTE 恢复，匿名 COW 保留。
- sanitizer 内核在恢复一个别名后返回 EINTR；状态为 4，FINISH/ABORT 被拒绝，重试 INSTALL 成功。
- 空 delta 不增加数据层；容量和预热预算不足在 seal 前拒绝；新 upper 提前创建；轮换后重放旧发布成功。
- 宿主执行固定一页增量的 20 次轮换，独立 OverlayBD reader 合并结果正确；这不替代 20 轮 guest/slot 回收测试。
- fsync 后强杀 VM 和服务，重开活动层并发布恢复根；新 VM 与独立原版 reader 均读到已确认的数据，卸载后 fsck 通过。

## 2. G1：原型验收

用例采用 P-xx 编号，与 PLAN 的 P0～P3 开发阶段区分。

| 编号 | 场景 | 通过条件与证据 |
| --- | --- | --- |
| P-01 | 直接使用合格基础层 | 持有原文件身份，payload offset 正确；独立 OverlayBD reader 与直接映射字节一致 |
| P-02 | 压缩、远端、512 B 碎片输入 | 导入后为未压缩整页层；逐字节一致；首次转换单列，重复导入复用结果 |
| P-03 | 共享祖先与不同父视图 | 不按实例复制整盘；共用祖先身份相同；同一部分 delta 在不同父内容上生成正确且不混淆的准备对象 |
| P-04 | upper 分配、覆盖、ZERO 与重用 | 完整 4 KiB 对齐；回执与独立索引解析一致；同槽覆盖稳定，失效/重分配代际变化 |
| P-05 | 写 A→fsync→写 B→fsync | 独立持久化检查得到 B，数据与索引水位一致；私有 folio 保留且再次写脏被捕获 |
| P-06 | 异步乱序与队列溢出 | 延迟旧同页 I/O、回执乱序/重复/缺口均不覆盖新版；背压/增量补取正确，无静默丢记录 |
| P-07 | 原文件封层与恢复读取 | upper→sealed 的 inode/payload offset 不变；封层额外正文复制为 0 B；原版 OverlayBD reader 可重开 |
| P-08 | 暂存绑定与写隔离 | seal 前 guest 无法访问暂存范围；seal 后旧 fd、请求、设备写均不能改变层内容 |
| P-09 | KVM 私有页切换 | 父的虚拟地址不变，原私有 PFN 切到文件 PFN；未修改共享 PTE/GPA 不变；已有修改页映射恢复后可直接读取 |
| P-10 | 两 VM 共享与 COW | 相同层文件位置对应同一 host PFN；写者产生独立私有页，另一实例读值不变 |
| P-11 | 上层增量 seal/restack | seal 只读取 upper 有效记录；正常交接不遍历历史全索引或重开全部 lower；ZERO 和重叠更新正确 |
| P-12 | 准备/封层失败 | I/O、文件空间、地址/slot、临时驻留失败不提前发布；seal 中断重放可恢复，未完成层不进入可用视图 |

P-05 的落盘验证使用独立对齐直接 I/O，或关闭测试对象的全部映射后进行对象范围驱逐/重读；文件数据与 OverlayBD 索引一起检查。共享性检查使用受控驻留的宿主 PFN 记录，保存 GFN→HVA→PFN 和 inode/offset。

## 3. G2：真实文件系统功能

每类用例逐字节对照参考模型，并验证正常卸载后的 e2fsck。独立读取器使用真实 OverlayBD，避免驱动和回执表共享同一种错误。

| 编号 | 场景 | 必须检查的行为 |
| --- | --- | --- |
| F-01 | read/pread/write/pwrite | 对齐、未对齐、跨页、短写、文件尾与稀疏空洞；完整覆盖不读 lower |
| F-02 | 驻留与 dirty 分离 | 同轮重复修改复用 folio，fsync/后台写回不移除私有项，未修改文件读不分配私有数据页 |
| F-03 | 异步写回与同步语义 | 非同步 write/首次 mmap COW 不等待持久化；O_SYNC/O_DSYNC、fsync/msync、FLUSH/FUA 等待对应完成 |
| F-04 | 元数据、journal、小 BIO | 整页合并正确，512 B 修改保留同页其他字节；barrier 不越序，运行层每页仅有一个完整来源 |
| F-05 | 混合与别名访问 | 多 fd、进程、MAP_SHARED、read/write/mmap 一致；写入来源也可以是同文件 mmap |
| F-06 | MAP_PRIVATE 与 VMA 生命周期 | 匿名 COW 不入层；关闭 fd 后 mmap 仍可用；fork/mprotect/munmap、可执行映射权限正确 |
| F-07 | 文件结构操作 | truncate、hole punch、部分/整页清零、重命名、unlink 后 fd、块重用无旧内容重现 |
| F-08 | 错误与并发 | ENOSPC/ENOMEM、坏用户地址、I/O 错误、同页 COW、写回/fault/truncate；无半页、丢写和锁死 |
| F-09 | 活动层与挂载重开 | 成功 fsync 的数据/索引在独立服务重开后成立；异常退出按 ext4 journal 语义恢复 |

所有测试区分文件数据、元数据/journal、临时写回缓冲；分别统计驻留和传输字节。旧私有集合清空的断言放在 INSTALL 后、thaw 前。

## 4. G3：checkpoint、分叉和恢复

| 编号 | 场景 | 必须检查的行为 |
| --- | --- | --- |
| C-01 | 两轮 checkpoint 与父继续 | 原挂载、inode、fd、VMA 保留；修改页转为文件映射，私有集合清空，新写进入新 upper |
| C-02 | 未修改共享工作集 | 已有共享 PTE/GPA 不变；不扫描并撤销整份文件的映射 |
| C-03 | 多进程的修改页别名 | 已有修改页 PTE 批量切换；匿名页保留；TLB 同步后旧 folio 无残留访问；从未访问的区域不批量造 PTE |
| C-04 | 四子实例、不同历史视图 | 同来源一个 host 数据页；不同版本独立；四写者 COW 后互不影响 |
| C-05 | 空/连续/离散增量 | 真空增量不造层；1/64/256/1024 页结果正确；物理范围合并与逻辑 delta 分别校验 |
| C-06 | 持续重写与末尾变化 | 后台准备后再次写、freeze 的最后 journal BIO、ZERO/重分配和晚回执，最终 fence 覆盖最新内容 |
| C-07 | 20 轮、固定修改量扩展历史 | 查询不形成历史链；正常 seal/restack 不全量重建；地址/slot 与引用可回收 |
| C-08 | ABORT 与 seal 失败 | seal 前 ABORT 可继续写；seal 开始后错误向前恢复，不重新开放旧 upper |
| C-09 | 发布/安装中断 | INTENT/SEAL/BIND/PUBLISH/INSTALL/ACK 各点中断；未完成绑定不发布，部分安装不恢复应用 |
| C-10 | 三类进程重启 | 控制器、OverlayBD 服务、QEMU 分别重启；事务、层、fence、根一致，历史快照独立重开正确 |
| C-11 | 错误与过期请求 | LayerId、offset、inode、epoch、generation、fence 不符被拒绝；正确重试幂等且引用不泄漏 |
| C-12 | mmap 竞争与 pin | staging 后 fork/mprotect/munmap/truncate 安全重验证；不支持的长期 pin 在 seal 前拒绝 |
| C-13 | orphan、READY 与引用回收 | 父的 unlink 文件继续有效，子处理 orphan；迟到 READY 不覆盖新来源；父退出不破坏存活子 |

故障测试同时检查存储文件、只读权限、最终变化集、VMM 实际绑定、guest 代际和最后发布根。中断后再次尝试旧写入口，检查历史层不可变。

## 5. G4：压力、sanitizer 与回归

T1 汇总并重跑 G1～G3，T2 完成压力/sanitizer/历史回归，T3 完成第 6 节性能对照。

- Rust 全量 cargo test --features overlaybd，以及 OverlayBD 的 upper、索引、seal/restack、flush、压缩导入和恢复回归；Python 控制、绑定、回执队列与事务回归。
- A9～A13 的共享、mmap、文件操作、checkpoint 和 READY 代际语义覆盖新后端。旧压缩/PENDING 准备用例保留为导入/兼容回归，A14 正式运行视图准入后不进入解压或拼页路径。
- basic、KASAN＋lockdep、KCSAN 各跑定向场景；fsx 至少 3 个固定种子、每种 2,000 次，fsstress 至少 4 个进程各 500 次。
- 使用确定性屏障触发旧 I/O 晚完成、晚回执、写回快照后再脏、准备后截断、seal 尾部错误与部分 PTE 安装，再增加随机交错。
- 任一字节/e2fsck 错误、WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断记为失败。此前 [A11 KCSAN 报告](../../performance/01-incremental-checkpoint/docs/VALIDATION.md)保留独立状态，本轮列出实际调用栈和定位结果。
- Rust 格式、Python 编译、shell 语法、文档链接与差异检查通过；测试进程和设备清理完成。

## 6. 性能与机制验收

正式结果存入 performance/03-resident-write-cache，包含 scripts/docs/results。主对照为 A14-before、A14-after、原版 AgentENV OverlayBD；使用相同内容、未压缩运行层、buffered I/O、同步语义与内存预算，完整记录原版配置差异。补充“仅 OverlayBD 后端优化”和“关闭提前准备”消融，分离后端收益与 DAX 新增成本。

| 指标 | 验收口径 |
| --- | --- |
| 运行期/封层解压与拼页 | 两类调用数和处理字节均为 0；首次导入另计 |
| 封层/DAX 接入额外正文复制 | upper→sealed 和 sealed→另一个 DAX 数据文件均为 0 B |
| 正常数据传输 | 应用复制、首次 COW、写回快照、guest→upper 传输与存储 I/O 分开计量 |
| 同步写盘 | 普通非同步请求不等待持久化；后台提交数、同步屏障数各自统计 |
| 位置获取 | 记录写回内生成的回执、批数、缺口补取；正常 checkpoint 逐页回查次数为 0 |
| 索引处理 | 记录 upper 有效项、最终刷新项；正常 seal/restack 的历史全量扫描/重开次数为 0 |
| DAX 绑定 | 按文件/物理连续范围批量；记录页数 D、范围数 R、RPC 批数、KVM slot 和尾部激活成本 |
| 映射交接 | 记录受影响别名 A、PTE 更新与 TLB 批次数；未修改共享 PTE 的撤销数为 0 |
| 恢复后首次访问 | 受控驻留、无后续变更时，原来存在的修改页映射已切换；记录 guest fault、KVM/EPT 事件和存储读，先测后预热 |
| 单物理副本 | 同一已封层来源跨 VM 同 host PFN；upper 宿主页到 sealed 页保留来源；guest 私有 PFN 的改变另列 |
| 全驻留与内存峰值 | guest 本轮私有页始终驻留；宿主临时预热、写回缓冲、页表/slot 元数据和总 PSS 分列 |
| 后台成本 | CPU 时间、处理字节、重复写回、队列深度、命中率、应用吞吐及 p95 延迟；记录预算和退避次数 |

checkpoint 计时从停止应用到恢复应用，分解为 freeze/final flush、最终回执/fence、seal/fsync、只读绑定、根发布、PTE/解析项安装、ack/thaw。并行阶段用时间线标识重叠，不能把阶段总和当成暂停时长。

每次配对比较 A14 − 原版 OverlayBD 的暂停差值，并报告恢复后首次读取差值；后台 CPU/I/O、checkpoint 前后整个工作负载耗时和峰值内存同时展示。统计 median、p95 和每对样本，原始数据完整保存。

矩阵覆盖 32/128 MiB 设备、4/16 MiB 映射文件、8/64/256 页连续/离散修改、1/4 个映射进程；增加 20 层固定修改量与持续覆盖热点页。主配置至少 4 对独立启动、每台 3 次 checkpoint，其余至少 2 对，交换顺序。

原型先在固定负载比较 PLAN 中的写回批大小、在途批数和范围请求大小，确定主配置后固定参数开展配对实验。补测小增量不满一批、队列背压和内存预算收紧，验证吞吐收益没有由等待凑批或资源峰值换来。

保持 D 不变增加设备规模/层数，核对额外索引与映射处理不随全盘页数扫描；增加 D/R/A 分别解释真正增长的工作。暂停缩短之外，必须解释重复写回、驻留峰值和后台争用的变化。

首次导入单独给出压缩大小、转换后空间、耗时/CPU/I/O、重复实例复用次数。最终归档源版本、构建环境、命令、逐页身份、日志和失败重放；G1～G4 完成后再更新已完成状态。
