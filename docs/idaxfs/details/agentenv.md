# AgentENV 对照

对照对象是 AgentENV 的存储路径：`uvm-ublk-daemon → OverlayBD → guest ext4`。实验用相同 QEMU、guest 内核、CPU 绑定、数据和探针，单独创建 ublk 设备与 daemon。这里计量文件系统 I/O、checkpoint 和缓存占用。

## 同步语义

AgentENV 基于提交 `2998bdfe2f808479086b233bfafda6b4e66798b9`。对照使用附带的[FLUSH 修复](../../benchmarks/agentenv/source.patch)：

- 声明 `UBLK_ATTR_VOLATILE_CACHE`，使 Linux 在同步时向后端提交 FLUSH。
- 识别 FLUSH 时跳过未定义的 `start_sector`，将请求送入已有的 data/index 同步路径。

该版本在结果中统一称为 **AgentENV（FLUSH 修复）**。验证记录显示：`fsync`、`fdatasync` 和 `O_DSYNC` 触发 data/index 同步，关闭重开后读回一致。[基线证据归档](../../performance/12-checkpoint-fsync/evidence/baseline.tar.xz)中的 `baseline-validation/summary.json`

普通写的计时包含 pwrite 完成，每项之后执行 fsync；fsync 负载将同步等待包含在计时内。checkpoint 使用 AgentENV restack，并持久化封层文件、命名视图、active 文件及目录。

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

源码与测量二进制哈希见 [manifest](../../benchmarks/agentenv/manifest.json)。后端启动方式见 [baseline.py](../../benchmarks/baseline.py)。

第 12 轮的两种系统共用 virtio-serial 事件协议，避免将旧的 100 ms 轮询计入一方或双方暂停。持续轨迹采用相同应用活跃时间序列、相同 20 秒预运行和 120 秒观测；IDAX 的 worker/staging 成本单列。FLUSH 修复与 AgentENV 数据/索引同步语义保持不变。
