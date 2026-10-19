# Incremental DAX 独立文件系统开发

依据 [实施计划](../docs/agentenv-incremental-dax/03-implementation-plan.md) 按 A1–A13 开发。
`src/` 是独立 Rust 存储库；`steps/A*/` 各自保存目的、实现说明、测试入口和实际结果。
没有完成内核挂载/DAX 验证之前，这个项目仅是文件系统的存储核心，不代表独立文件系统验收通过。

所有编号属于同一个持久 store。镜像和 checkpoint 使用同一种只读层。
模块通过层编号、字节范围和共享文件位置连接，不依赖 AgentENV 沙箱生命周期。
数据验证直接比较字节、编号和 inode/offset，不增加内容摘要校验。

运行：`cargo test`。需要 Linux 和 Rust；OverlayBD 兼容测试需要能够编译当前 AgentENV 的较新 Rust。
每步详细说明见对应目录。开发状态和未通过项以各步 `RESULTS.md` 为准。
