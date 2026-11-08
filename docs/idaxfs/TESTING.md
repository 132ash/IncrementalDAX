# 测试方案与复现

当前 P20 的准备、转换、并发、跨代及性能复现见[阶段测试方案](../performance/20-write-transition/docs/TESTING.md)，执行结果见[阶段结果](../performance/20-write-transition/docs/RESULTS.md)。

当前验证覆盖第 17 轮的 KVM 映射保留、P/Q 写时复制、一致内存切分与后台保存。完整方案和命令统一维护在[测试方案](../performance/17-inplace-dax-seal/docs/TESTING.md)、[复现入口](../performance/17-inplace-dax-seal/docs/REPRODUCE.md)；实际数据见[本轮结果](../performance/17-inplace-dax-seal/docs/RESULTS.md)。

## 分阶段检查

| 阶段 | 检查 |
| --- | --- |
| A：宿主权限 | 256 MiB KVM 探针、并发写、大页边界、旧可写别名、重复与过期请求 |
| B：读写映射 | Q 重复写、P→Q 共享别名、fork、MAP_PRIVATE、短复制、分配失败、两代连续使用 |
| C：内存切分 | 文件数据与命名空间一致、双确认、同步依赖、四个故障点、服务重启、持久根独立读回 |
| D：性能与共享 | durable/memory 配对、1/4 线程读写、恢复后混合负载、256 MiB 双消费者与各 4 MiB 私有修改 |

Rust、Python、basic、KASAN、KCSAN 按改动范围运行。KASAN 检查越界和释放后使用，KCSAN 检查数据竞争。核心压力使用 fsx 种子 17017 的 20,000 次操作和 fsstress 的 4 个 worker 各 4,000 次操作。[阶段验证](../performance/17-inplace-dax-seal/docs/details/VALIDATION.md)记录断言、修复和复验。

## 测量口径

性能 VM 使用 16 vCPU、1 GiB 逻辑盘和 256 MiB 工作集；IDAX 为 3 GiB 普通 RAM 加池窗口，OverlayBD 为 4 GiB RAM。vCPU 固定到宿主 CPU 2、4、…、32，后端与控制器使用 34、36、…、42。

checkpoint 每场景三个新 VM，交替系统顺序，全部串行执行。读写使用同文件、1/4 线程，预热 0.25 秒后计时 3 秒。超过目标差距的项目补配对复测。

durable 在持久根发布后恢复；memory 在一致内存根发布后恢复，并单独等待 durable 确认。分别记录暂停、首次读取、请求至持久化和完整负载墙钟。每个持久快照由独立 OverlayBD reader 展开，逐字节核对内容并执行 e2fsck。PFN 是物理页编号，用于确认跨 VM 实际共享。

## 执行与归档

从仓库根目录执行：

```bash
source incremental-dax/env.sh
python3 performance/17-inplace-dax-seal/scripts/core.py --suite checkpoint --output results/p17-local/checkpoint
python3 performance/17-inplace-dax-seal/scripts/core.py --suite io --output results/p17-local/io
```

构建和功能检查先按[复现入口](../performance/17-inplace-dax-seal/docs/REPRODUCE.md)完成。结果保存在 `results/`，临时 VM 文件位于 `runtime/runs/`；验证后归档日志、命令、配置和样本，再清理对应的大镜像。

历史完整矩阵见[第 15 轮](../performance/15-full-evaluation/README.md)、[第 16 轮](../performance/16-checkpoint-handoff/README.md)及[第 17 轮起点](../performance/17-inplace-dax-seal/docs/BASELINE.md)。
