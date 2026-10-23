# Incremental DAX 独立文件系统开发

依据 [实施计划](../docs/agentenv-incremental-dax/03-implementation-plan.md) 按 A1–A13 开发。
`src/` 是独立 Rust 存储库；`steps/A*/` 各自保存目的、实现说明、测试入口和实际结果。
当前已完成 A1–A8 存储核心和 [A9 只读分层 DAX](steps/A9/README.md)：真实 ext4 独立挂载、
固定设备内追加独立文件绑定、跨挂载/跨 VM 共享。
[A10 挂载后私有写入](steps/A10/README.md) 已实现普通文件的页级 DAX/COW 分流、
元数据 BIO COW 和独立 upper 写回。[A11 混合 mmap](steps/A11/README.md) 已完成
共享 DAX/私有 folio fault 分流和 PTE 生命周期。
[A12 暂停窗口 checkpoint](steps/A12/README.md) 已完成原文件封层、增量绑定、fd/VMA 交接和增量索引。
[A13 后台准备](steps/A13/README.md) 已实现有界队列、按身份合并请求、代际校验和逐 VM 就绪发布。

所有编号属于同一个持久 store。镜像和 checkpoint 使用同一种只读层。
模块通过层编号、字节范围和共享文件位置连接，不依赖 AgentENV 沙箱生命周期。
数据验证直接比较字节、编号和 inode/offset，不增加内容摘要校验。

运行：`cargo test`。需要 Linux 和 Rust；OverlayBD 兼容测试需要能够编译当前 AgentENV 的较新 Rust。
每步详细说明见对应目录。开发状态和未通过项以各步 `RESULTS.md` 为准。

工作目录统一为 `/home/shao/IncrementalDAX_moti/incremental-dax`，执行 `source env.sh`
会进入此目录并启用项目内持久 Rust 工具链。

A9–A13 的环境与实现计划已经拆分：

- [已准备的环境](../docs/agentenv-incremental-dax/04-prepared-environment.md)：实际目录、内核、guest 工具和验证入口。
- [DAX 实现计划](../docs/agentenv-incremental-dax/05-dax-implementation-plan.md)：待开发的 guest 文件系统和设备协议。
- [Linux 环境操作说明](linux/README.md)：构建、自动测试和交互 guest。
- [环境验证结果](results/environment/README.md)：本次实际结果与原始记录。

环境测试与 A9 功能验收分别记录；A9 结果见 [steps/A9/RESULTS.md](steps/A9/RESULTS.md)。
内核修改目标是 guest；宿主内核和引导配置保持原状。
