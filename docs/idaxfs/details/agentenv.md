# AgentENV 对照

文档中的 **OverlayBD** 指 AgentENV 集成的 OverlayBD 存储路径：`guest ext4 → virtio-blk → 宿主 ublk → uvm-ublk-daemon → OverlayBD`。ublk 让用户态服务提供 Linux 块设备。实验使用相同 QEMU、guest 内核、CPU 绑定、数据和探针，每个实例单独创建 ublk 设备与 daemon，比较文件系统 I/O、checkpoint 和缓存占用。

## 同步语义

AgentENV 基于提交 `2998bdfe2f808479086b233bfafda6b4e66798b9`。对照使用附带的[FLUSH 修复](../../benchmarks/agentenv/source.patch)：

- 声明 `UBLK_ATTR_VOLATILE_CACHE`，使 Linux 在同步时向后端提交 FLUSH。
- 识别 FLUSH 时跳过未定义的 `start_sector`，将请求送入已有的 data/index 同步路径。

FLUSH 是要求设备完成先前写入持久化的请求。同步验证检查 `fsync`、`fdatasync` 和 `O_DSYNC` 触发 data/index 同步，并在关闭重开后核对内容。验证脚本为 [verify_overlaybd_flush.py](../../benchmarks/verify_overlaybd_flush.py)。

普通写的计时包含 pwrite 完成，每项之后执行 fsync；fsync 负载将同步等待包含在计时内。checkpoint 使用 AgentENV restack，将当前 upper 封层并接入新的 upper，同时持久化封层文件、命名视图、active 文件及目录。

## 构建

在 `incremental-dax/` 执行一次：

```bash
source env.sh
git -C ../baselines/AgentENV worktree add --detach \
  "$PWD/build/agentenv-durable-source" 2998bdfe2f808479086b233bfafda6b4e66798b9
git -C build/agentenv-durable-source apply "$PWD/benchmarks/agentenv/source.patch"
cargo build --release --locked --manifest-path build/agentenv-durable-source/Cargo.toml \
  -p uvm-ublk-daemon --target-dir build/agentenv-durable-target -j 8
```

对照固定源码提交及上述 FLUSH 补丁，构建产物路径和运行配置随样本保存。后端启动方式见 [baseline.py](../../benchmarks/baseline.py)。

两种系统共用持久 virtio-serial 事件通道，在相同数据盘与工作负载下依次测量。每个封层通过独立逐字节读回和 e2fsck 检查后保存统计并清理运行盘。当前配对次数、场景和结果见[测试方案](../TESTING.md)与[性能结果](../RESULTS.md)。
