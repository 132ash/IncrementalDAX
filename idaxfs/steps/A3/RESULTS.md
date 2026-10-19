# A3 实测结果

2026-10-19，Rust 1.94.0。`cargo test --features overlaybd --test a3 --test a3_overlaybd`：
两个测试分别 1 passed，0 failed，0 ignored。

真实 AgentENV LSMTFile 产生 .commit，再由它的 zfile_compress 生成 LZ4 容器；两种输入
经 merged mapping 导入后，所有页与 LSMTReadOnlyFile 的参考读取逐字节一致。
512B 局部修改正确；raw 对齐页保留原 inode/offset；尾页、部分零、父来源变化和
组合页重复引用均通过。没有使用新格式替代原格式来宣称兼容。

远程 VirtualFile 可以接入同一适配器，真实远程服务未测试。OverlayBD minimal feature
编译有上游 dead_code/unused 警告，本步骤没有改动上游代码。依赖中原有 sha2 属于
AgentENV 内部实现；本项目没有新增摘要校验流程。
