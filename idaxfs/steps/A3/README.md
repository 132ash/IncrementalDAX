# A3：复用 AgentENV 输入格式，生成完整页

目的：上层统一使用 `(LayerId, 对齐偏移) → 文件/偏移`，不理解压缩与 512B 拼接。

`src/sources.rs` 提供 LayerSource、PagePreparer；`overlay` feature 直接依赖
`baselines/AgentENV/storage/overlaybd`，不复制或改写格式解析器。import_mappings 接收
OverlayBD 已合并的 SegmentMapping，并将 tag 转为稳定层编号，将 512B 转为字节。
ZFile 内 moffset 指向解压流，必须通过 OverlaySource 读取，不能 mmap 压缩容器。
远程输入可以传入 AgentENV 已构造的 VirtualFile；本步没有配置真实远程账号和网络测试。

完整对齐 raw 页返回原 inode/offset；尾页补零。组合页登记键含所有来源 LayerId、
源偏移、页内范围及有效长度。同一增量搭配不同父内容不会误复用。准备过程只发布
完整的、fsync 后的只读文件；失败或中途退出留下的 pending 文件不被读者使用。

运行 `bash test.sh`。实际创建 AgentENV .commit 和 LZ4 压缩 .commit，由同一库的
LSMTReadOnlyFile 作为字节参考；另测 512B 覆盖、部分零、尾页、组合页复用和原 inode。
远程读取共用 VirtualFile 适配接口，但不能把本地压缩测试当成远程集成测试通过。
core 为同步接口，在异步宿主中需用 spawn_blocking 调用 OverlaySource，避免嵌套 runtime。
