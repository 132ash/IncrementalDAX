# 功能验证与现有测试覆盖

性能数据和下一步性能补测分别见[结果](../performance/RESULTS.md)与[计划](../performance/PLAN.md)。本页说明共享、修改、持久化和恢复应满足的行为。

## 1. 检查内容

| 检查 | 场景 | 验证结果 |
| --- | --- | --- |
| 共享与私有化 | 多 VM 读同一来源，一个 VM 整页/部分页写 | 同来源 PFN 相同；未修改字节保留，其他 VM 内容不变 |
| 文件别名 | read/pwrite、两个 MAP_SHARED、一个 MAP_PRIVATE | 文件与共享别名一致，已有匿名副本独立 |
| 在线首访 | 并发访问未登记小节，随后回收重读 | 内容正确，同一小节只登记一次，回收后可重装共享范围 |
| 布局变化 | 长大、截短、打洞、删除重建、硬链接 | inode 代次和可见范围更新，旧共享记录退出 |
| 写回与同步 | fsync、fdatasync、O_DSYNC、FLUSH/FUA | 同步返回后 data/index 可恢复，错误传回调用者 |
| 增量 checkpoint | A 基础、B/C 修改不同页，分别恢复 | 单文件可引用多个来源，旧切点保存对应内容 |
| 完整 VM 恢复 | 父 VM 继续，多个 child 从同一状态恢复 | 来源坐标与设备状态匹配，PFN 共享，各自写入隔离 |
| 固定页和引用 | GUP/pin、mlock、在途访问后释放 | 固定普通页保留，最后引用退出后描述释放 |
| 发布中断 | 封层尾部未完成、封层完成未发布、配置已发布 | 按持久 index/trailer/config 恢复对应状态 |
| 清单格式 | 错误版本/策略、越界、截断、来源替换 | 校验失败，未完成实例清理绑定和 FD |

内容采用直接字节比较；物理共享比较相同来源代次和偏移的宿主 PFN。原始日志同时保存内核报告、来源状态、设备描述和退出清理结果。

## 2. 当前代码检查入口

在 `incremental-dax/` 中执行：

```bash
source env.sh
cargo test --features ublk
python3 -m unittest discover -s tests/unit -v
python3 -m unittest discover -s performance/scripts/tests -v
```

与当前清单和恢复直接相关的 Python 模块是 `test_native_catalog.py`、`test_prepared_catalog.py`、`test_native_bindings.py`、`test_native_memory.py`、`test_memory_footprint.py` 和 `test_control_channel.py`。Rust native 封层与持久恢复检查位于 [native.rs](../src/bin/support/native.rs)。

## 3. VM 检查

当前参数和镜像准备见[性能复现](../performance/TESTING.md)。下面的 `s1` 使用预生成清单与二进制发布：

```bash
common=(--reporting-order 9 --reclaim inference --descriptors trained
        --source-policy adaptive --min-native-bytes 524288
        --dense-hint-bytes 65536 --hint-cache on
        --catalog-format prepared-binary --omit-empty --source-bindings envelope)

python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/native-smoke --profile kasan \
  --stage smoke branch --systems s1 --rounds 3 "${common[@]}"

python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/catalog-lifecycle \
  --stage startup-lifecycle --systems s1 --rounds 1 "${common[@]}"

python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/native-rollout \
  --stage rollout --systems s1 --rounds 1 "${common[@]}"
```

`startup-lifecycle` 合并检查 A/B/C 三代、B/C 保留切点恢复、同文件多来源、小文件变大/截短及父子写隔离。`rollout` 为 32 代覆盖写，在第 8/16/24/32 代恢复三个 child，并重放保留的旧切点。

## 4. 已保存的检查结果

| 批次 | 覆盖与结果 | 记录 |
| --- | --- | --- |
| 内存优化主矩阵 | 54 个样本；108 组非空 PFN 比较、576 次 Direct I/O FD 检查；90 个 native 实例退出描述归零 | [audit.json](../performance/data/20261129-memory-footprint/selected/audit.json) |
| 内存优化生命周期 | 32 代、12 次当前切点恢复、第 24/32 代旧切点重放 | [rollout-final](../performance/data/20261129-memory-footprint/selected/rollout-final/) |
| checkpoint 最终 | 当时 84 项控制器检查、21 项后端检查；basic/KASAN 九个故障边界及 32 代生命周期 | [functional-audit.json](../performance/data/20261129-checkpoint-latency/functional-audit.json) |
| 启动优化验收 | 32 个 native 实例退出描述归零；36 组 PFN 一致，127 次 Direct I/O 检查通过 | [audit.json](../performance/data/20261129-startup-preparation/final/audit.json) |

以上数字来自对应批次，审计记录保存当时的检查结果。最新验证为 checkpoint 阶段；Git 数据保留测量与审计输出，已删除重复源码和完整日志，边界见[数据索引](../performance/data/README.md)。

## 5. 观察与性能分开

KASAN、lockdep、cProfile、逐页事件和详细驻留/FIEMAP 扫描用于独立检查或诊断。正式工具计时关闭这些观察，轻量分段计时在工具开始前撤销包装。内存采样等待双方相同的页报告窗口，驻留核对时间另记。

早期池测试 `tests/guest/seal`、`tests/guest/memory` 继续保留，用于旧路线回归。当前 native 验证以本页入口为准。清理结果应包含设备描述归零、产物 FD 关闭、QEMU/backend/cgroup 退出及私有运行目录释放。
