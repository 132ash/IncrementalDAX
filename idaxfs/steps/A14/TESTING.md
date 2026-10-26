# A14 测试与验收计划

**状态：待实现、待执行。** 以下是原型和文件系统开发要交付的测试入口及通过条件；实际运行记录填入 [RESULTS.md](RESULTS.md)。

## 1. 入口与环境

沿用 A12/A13：`test.sh` 增量准备 guest 补丁、构建 QEMU 和 basic/kasan/kcsan 内核、运行 Rust 回归，再串行运行对应真实 guest。每次运行使用独立工作盘和 `validation/<run-id>/`，同时保存成功与失败日志。

开发时交付以下文件：

| 文件 | 职责 |
| --- | --- |
| `test.rs` | 分配/来源模型、持久记录、引用和事务故障的 Rust 回归；注册 Cargo 的 `a14` test target |
| `prototype.py` | 原始设备的可写映射、驻留、flush、权限转换和跨 VM PFN 验证 |
| `run.py` | 完整 ext4 场景、多个子实例、控制器重建和新 VMM 恢复 |
| `guest_test.py` / `guest_init.sh` | read/write/mmap、fsync、checkpoint、文件系统检查和精确事件记录 |
| `test.sh` | 构建与三个 profile 的统一入口；最后接入 `tests/audit.sh` |

拟交付的命令接口：

```bash
source /home/shao/IncrementalDAX_moti/incremental-dax/env.sh
cargo test --features overlaybd --test a14 -- --nocapture
python3 steps/A14/prototype.py --profile basic --validation-dir steps/A14/validation/my-prototype
python3 steps/A14/run.py --profile basic --validation-dir steps/A14/validation/my-filesystem
bash steps/A14/test.sh basic
bash steps/A14/test.sh                  # basic、KASAN/lockdep、KCSAN
bash tests/audit.sh basic kasan kcsan   # A14 接入后覆盖 A9～A14
```

默认使用现有 32 MiB ext4、1 GiB/4 vCPU guest，原型两台 VM。完整共享检查使用四个不同代际的子实例。全部使用真实 KVM；性能测试与编译、sanitizer、压力测试分时执行。

basic 可通过 `--pressure` 对本次进程使用专属 cgroup 施加短时受控压力，复用 A9 的压力工具。当前轮驻留页和封层后可回收页分开验证。只处理本次实验文件、映射和进程。

## 2. G1：原型验收

| 编号 | 场景 | 通过条件与证据 |
| --- | --- | --- |
| P1 | owner 写宿主文件后备页 | guest 字节、host 映射字节一致；GFN→HVA→PFN 与 inode/offset 全链路记录 |
| P2 | 分配、完整/部分写、零初始化 | 新槽位无旧字节暴露；同轮重复修改复用槽位；部分写其余字节正确 |
| P3 | 全量驻留与资源失败 | 局部压力下当前轮已分配页均驻留；锁页/slot/地址/文件容量失败不破坏旧数据 |
| P4 | 写 A→fsync→写 B→fsync | 第二次写使用原映射，独立持久化检查得到 B；dirty 序号和 host flush 完成相符 |
| P5 | FLUSH/FUA、写回延迟与错误 | 数据及槽位记录按 barrier 顺序完成；失败返回错误，不确认未完成水位 |
| P6 | 原地封层 | 受控驻留交接前后 inode/offset、host PFN 和父 GPA 相同；封层向另一数据页或后备对象复制的正文为 0 B |
| P7 | 全写入口撤销 | 原可写 mmap、另一个进程别名、设备直接写、旧 fd/控制请求均不能改变已封层字节 |
| P8 | 第二台 VM 共享与 COW | 相同来源同 host PFN；不同 GPA 仍共享；写者获得新页，非写者保持旧值 |
| P9 | 权限转换与首次读 | 原父读取 PTE 保留，旧共享 chunk 地址不变；记录首次读取及 KVM/TLB 事件，先测量后预热 |
| P10 | 转换中断与重复命令 | 转换一半仍不发布，重试收敛；精确重复幂等，旧 owner/epoch 请求被拒绝 |

P4/P5 的持久化检查读实际后备数据与活动映射记录，使用独立直接 I/O 或测试对象范围的驱逐/重读。普通 mmap 互读用于共享性验证，单独列出。

## 3. G2：真实文件系统功能

每类用例逐字节对照独立参考模型，并在测试结束后正常卸载、执行 e2fsck。

| 编号 | 场景 | 必须检查的行为 |
| --- | --- | --- |
| F1 | read/pread/write/pwrite | 对齐、未对齐、跨页、短写、文件尾和稀疏空洞；完整覆盖无需 lower 读取 |
| F2 | 同轮修改集合 | 第一次修改增加一个私有项，重复写不增加；fsync 后仍驻留；读未修改数据不分配私有数据槽位 |
| F3 | 写回语义 | 普通 write/首次 mmap COW 无同步持久化 BIO；O_SYNC/O_DSYNC、fsync/msync、FLUSH/FUA 等待对应完成 |
| F4 | 同文件混合访问 | 多 fd、多进程 MAP_SHARED、read/write/mmap 相互立即可见，write 的输入也可以是同文件 mmap |
| F5 | MAP_PRIVATE 与映射生命周期 | 匿名修改不入层；关闭 fd 后 mmap 可用；匿名 COW 跨 checkpoint 保留；可执行映射可读 |
| F6 | 文件结构操作 | 创建、扩展、truncate、hole punch、清零、重命名、目录操作、unlink 后 fd 继续使用；块重用无陈旧数据 |
| F7 | ext4 元数据与 journal | BIO 与文件数据访问同一逻辑设备视图，barrier 顺序正确，正常恢复与 e2fsck 通过 |
| F8 | 错误与并发 | ENOSPC/ENOMEM、坏用户地址、I/O 错误、并发写/fsync/fault/truncate；无半初始化页和锁死 |
| F9 | 活动层持久化与重开 | 成功 fsync 的页及逻辑槽位记录可在独立设备重开后读出；多次 flush 后再次修改不丢写 |

使用测试文件身份区分应用数据与 ext4 元数据，分别统计私有页。清空本轮私有集合的断言放在 INSTALL 后、thaw 前，thaw 后的元数据修改另行计数。

## 4. G3：checkpoint、分叉和恢复

| 编号 | 场景 | 必须检查的行为 |
| --- | --- | --- |
| C1 | 两轮封层与父继续 | 原挂载、inode、fd、VMA 保留；上一轮私有项转共享，同一 host PFN；新轮写入新 epoch |
| C2 | 未修改工作集 | 已 fault 的旧共享页读取 PTE、GPA 和来源保持；checkpoint 不扫描并撤销其读取映射 |
| C3 | 四子实例、不同层视图 | 共用来源只保留一份驻留数据；不同版本保留不同来源；四个写者 COW 后互不影响 |
| C4 | 空增量、小增量、大增量 | 无变化时复用数据视图；1/64/256/1024 页修改正确；分散逻辑页按连续物理槽位批量管理 |
| C5 | 20 轮重叠修改 | 私有集合每轮重置；当前映射无历史查找链；容量与 chunk 占用可解释，释放后可复用 |
| C6 | ABORT 与再次写脏 | REVOKE 前 ABORT 恢复合法写入；原驻留页再次写入后下一次 fsync/checkpoint 得到新内容 |
| C7 | 不可逆交接后的恢复 | PERSIST/REVOKE/REGISTER/PUBLISH/INSTALL/ACK 各点中断后按实际状态恢复，无旧层重新可写 |
| C8 | 错误 delta / 重复控制 | 错误 LayerId、inode、offset、范围、未完成绑定及旧代际被拒绝；临时引用释放，正确请求可重试 |
| C9 | 新 QEMU 恢复 | 空绑定表按持久布局重建；各历史视图字节、文件系统和层身份正确 |
| C10 | orphan 与匿名内存 | 父的打开后 unlink 文件可用；子正常挂载处理 orphan；MAP_PRIVATE 匿名内容不进入快照文件 |
| C11 | A13 READY 竞争 | 完整覆盖 PENDING 页不读 lower；迟到 READY 不覆盖私有或已封层版本；其他实例仍可使用准备结果 |
| C12 | 引用和驻留释放 | 父退出/快照删除不影响存活子；交接后旧 epoch 锁页释放；全部引用释放后对象和 chunk 可回收 |

故障测试同时检查事务文件、VMM 实际权限、guest 状态和最后发布根。恢复后通过旧可写别名再次尝试写入，确认封层内容完整。所有跳过、错误和失败日志在对应运行目录单独记录。

## 5. G4：压力、sanitizer 与回归

最终验收分三步：T1 汇总并重跑 G1～G3 定向用例，T2 完成下面的压力、sanitizer 和历史回归，T3 执行第 6 节性能对照。三步均保留独立结果。

- Rust 全量 `cargo test --features overlaybd`，包括新的 A14 独立字节/来源模型；Python 运行时表、绑定、事务及分配器回归。
- A9～A13 的共享、文件操作、mmap、checkpoint 和后台准备语义在 A14 新后端重新运行。旧实现断言按新模型调整，原有字节和隔离断言保留。
- A14 basic、KASAN＋lockdep、KCSAN 分别运行定向用例；真实挂载跑 fsx 至少 3 个固定种子、每种 2,000 次操作，fsstress 至少 4 个进程各 500 次操作。
- 并发覆盖同页首次 COW、写回后再次写、fault 与截断、READY 与写入、checkpoint 与最后一笔 BIO。使用可控屏障构造顺序，再增加随机交错。
- 任一文件字节/e2fsck 错误、WARNING、BUG、Oops、KASAN/KCSAN 或锁诊断均记录为失败。此前 [A11 KCSAN 报告](../../performance/01-incremental-checkpoint/docs/VALIDATION.md)保留独立状态，本轮报告列出实际调用栈与定位结果。
- Rust 格式、Python 编译、shell 语法、文档链接和差异空白检查通过，测试进程与本次设备清理完成。

## 6. 性能与机制验收

在 `performance/03-resident-write-cache/` 保存 A14-before、A14-after 和真实 OverlayBD 三方对照。沿用 02 轮的文件系统 checkpoint 计时方法，分开首次/重复、guest 冷/热缓存及恢复后访问；宿主数据状态和驻留预算同时记录。

| 指标 | A14 目标 / 检查方式 |
| --- | --- |
| 普通写入同步持久化次数 | 非同步请求为 0；从驱动计数和事件确认 |
| 本轮私有页驻留 | 所有已分配页驻留；数据/元数据分别计数，压力中保持 |
| 封层额外正文搬移 | 向另一数据页或后备对象复制的正文为 0 B；应用复制、COW 复制、原值标脏触碰和存储 I/O 分开计量 |
| 原地共享 | 原型与真实文件页均核对封层前后 host PFN，跨 VM 核对来源到 PFN 的唯一性 |
| 父实例恢复后读取 | 无 checkpoint 导致的全文件 PTE 重建；受控驻留下已有文件读映射不发生数据 fault，EPT 权限同步成本单列 |
| 运行时查询 | 连续范围批量读取；查找次数与历史层数无关，按访问字节/范围统计 |
| 私有集合交接 | INSTALL 后旧私有集合为 0；同一数据转入共享身份，记录保持原地址 |
| 地址与 slot 成本 | 每 chunk/范围计数，记录已用/预留/内部空闲；容量失败行为正确 |

性能矩阵覆盖 32/128 MiB 设备、4/16 MiB 映射文件、8/64/256 页修改、连续/分散写入；另测 1024 页和 20 轮历史的功能/容量行为。主配置至少 4 对独立启动，每台 3 次 checkpoint，其余至少 2 对，交换运行顺序并保留全部样本。

报告分别给出：普通写入、首次旧页 COW、热 pread、热 mmap、checkpoint 各阶段、恢复后首次触碰、驻留锁页和权限转换成本。预期普通写和恢复后访问明显改善；具体幅度由本轮样本给出。

最终归档 `RESULTS.md`、机器摘要、guest/QEMU/host 日志、逐页身份记录、失败重放记录、源版本和构建环境。G1～G4 全部完成后，将 A14 状态更新为已完成，并同步当前实现文档及性能索引。
