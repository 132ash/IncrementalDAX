# A7：视图分叉

目的：父继续运行，从相同不可变视图创建兄弟、孙实例和延迟启动实例。

`branch::fork` 仅共享 ViewIndex 的 Arc 根并分配空 WritableLayer，不接受活跃 upper。
这一层有意保持很薄，所有写隔离和封层行为复用 A5/A6。视图和 SharedPageStore
必须属于同一个 catalog；LayerId 不跨 catalog 使用。

运行 `bash test.sh`：8 个并发子实例修改同一页，父继续写，子再次封层并生成孙实例，
最后延迟创建新分支。除了字节比较，还检查空 upper 大小、共享叶子、祖先身份和实际
inode/offset。分叉动作不读取或复制 layer 数据。本步仍是 core 句柄，不是 Linux 挂载。
