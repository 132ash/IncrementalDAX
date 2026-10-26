# Incremental DAX 独立文件系统开发

依据 [实施计划](../docs/agentenv-incremental-dax/design/03-implementation-plan.md) 按 A1–A13 开发。
`src/` 是独立 Rust 存储库；`steps/A*/` 各自保存目的、实现说明、测试入口和实际结果。
当前已完成 A1–A8 存储核心和 [A9 只读分层 DAX](steps/A9/README.md)：真实 ext4 独立挂载、
固定设备内追加独立文件绑定、跨挂载/跨 VM 共享。
[A10 挂载后私有写入](steps/A10/README.md) 已实现普通文件的页级 DAX/COW 分流、
元数据 BIO COW 和独立 upper 写回。[A11 混合 mmap](steps/A11/README.md) 已完成
共享 DAX/私有 folio fault 分流和 PTE 生命周期。
[A12 暂停窗口 checkpoint](steps/A12/README.md) 已完成原文件封层、增量绑定、fd/VMA 交接和增量索引。
[A13 后台准备](steps/A13/README.md) 已实现有界队列、按身份合并请求、代际校验和逐 VM 就绪发布。

[A14 OverlayBD 原文件封层与增量 DAX 映射](steps/A14/README.md) 已实现核心路径：guest 驻留私有缓存、真实 OverlayBD 整页写回与原文件封层、宿主范围预热、修改页已有映射恢复。已执行 basic、KASAN/lockdep、KCSAN 定向验证、四 VM 物理共享和小盘 fsx/fsstress。完整 G1～G4 仍有未完成项，目前剩余批量 TLB/绑定优化、完整故障矩阵及配对性能实验；mmap 稳定快照、INSTALL 中断重放、空增量和活动层崩溃恢复已补齐，详见 [A14 结果与边界](steps/A14/RESULTS.md)。

易读说明：[当前实现](../docs/agentenv-incremental-dax/current/implementation.md)。本次审查修复五类问题，36 项 Rust 测试通过，真实挂载补充了 fsx/fsstress；扩展 KCSAN 仍有未解决诊断。统一复现入口为 `bash tests/audit.sh basic kasan kcsan`。

checkpoint 已进一步实现运行时映射按修改页更新、物理区间合并与批量绑定，并优化冻结期间写回和索引读取。32 MiB / 64 页连续写的成对实验中，串行操作耗时中位数由 651.8 ms 降到 107.6 ms；详细口径、OverlayBD 后端参考和原始数据见 [performance/](performance/README.md)。

所有编号属于同一个持久 store。镜像和 checkpoint 使用同一种只读层。
模块通过层编号、字节范围和共享文件位置连接，不依赖 AgentENV 沙箱生命周期。
数据验证直接比较字节、编号和 inode/offset，不增加内容摘要校验。

运行完整存储回归：`cargo test --features overlaybd`。需要 Linux 和 Rust；OverlayBD 兼容测试需要能够编译当前 AgentENV 的较新 Rust。
每步详细说明见对应目录。各步 `RESULTS.md` 保留历史验收；当前结论以 [2026-10-24 审查](../docs/agentenv-incremental-dax/current/validation.md) 为准。

工作目录统一为 `/home/shao/IncrementalDAX_moti/incremental-dax`，执行 `source env.sh`
会进入此目录并启用项目内持久 Rust 工具链。

A9–A13 的环境与实现计划已经拆分：

- [已准备的环境](../docs/agentenv-incremental-dax/reference/04-prepared-environment.md)：实际目录、内核、guest 工具和验证入口。
- [DAX 实现计划](../docs/agentenv-incremental-dax/design/05-dax-implementation-plan.md)：guest 文件系统和设备协议的设计、验收规格。
- [Linux 环境操作说明](linux/README.md)：构建、自动测试和交互 guest。
- [环境验证结果](results/environment/README.md)：本次实际结果与原始记录。

环境测试与 A9 功能验收分别记录；A9 结果见 [steps/A9/RESULTS.md](steps/A9/RESULTS.md)。
内核修改目标是 guest；宿主内核和引导配置保持原状。
