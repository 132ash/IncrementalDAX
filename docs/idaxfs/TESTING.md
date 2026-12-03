# 功能验证与复现

功能检查验证内容、物理共享、持久化、恢复和资源生命周期。性能比较使用独立的正常样本及详细 I/O 回放，配置见[实验指南](../../idaxfs/performance/TESTING.md)。

## 功能覆盖

| 检查 | 主要断言 |
| --- | --- |
| 共享与写入隔离 | 相同来源偏移使用相同 host PFN；某个 VM 修改后，其他 VM 内容保持原版本 |
| read 与 mmap 别名 | read/pwrite/MAP_SHARED 一致，已有 MAP_PRIVATE 匿名副本独立 |
| 按需解析与尾部 | 未访问文件不发布记录，尾部有效字节正确、EOF 后为零，私有覆盖优先 |
| 范围与生命周期 | 逐 inode 用户态打开为 0；截短、打洞、删除重建及回收后重读正确 |
| 紧凑窗口 | 描述随实际范围增长；pin、在途引用与 PTE 退出后才复用槽位 |
| 持久发布 | FLUSH/FUA 与 checkpoint 同步 data/index；10 个提交中断边界可恢复 |
| 增量共享 | 新封存内容参与父子共享；保留第 1 / 31 / 32 代内容及独立分支正确 |
| 完整 VM 恢复 | 来源代次和设备坐标一致，父子独立 upper，恢复后可执行工具 |
| 版本 GC | 保护磁盘根、guest 读取根和保留切点；32 代额外正文复制、GC 积压均为 0 |
| 退出清理 | 设备描述归零、FD 关闭、QEMU/backend/cgroup 退出、私有运行目录释放 |

内容采用直接字节比较，物理共享按来源及偏移比较 PFN。内核报告、来源状态、设备描述和退出结果保存在各次运行中。

## 本地检查

```bash
source env.sh
/usr/bin/python3 linux/idax/prepare.py
/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v
/usr/bin/python3 -m unittest discover -s tests/unit -v
/usr/bin/python3 performance/scripts/lightweight_hints_test.py
cargo test --features ublk --bin idax-overlaybd
```

性能脚本单元测试覆盖范围、根关联与 GC、恢复提示、迁移 FD、同步写回、协议及指标分类。`tests/unit` 检查控制通道与基础事务状态；native 后端检查位于 [native.rs](../../idaxfs/src/bin/support/native.rs)。

## 当前实现的 VM 检查

以下命令使用当前工作区代码及构建产物，输出选择新目录。`--systems native` 对应 IDAX。

```bash
common=(--reporting-order 9 --reclaim inference --descriptors trained
        --source-policy adaptive --min-native-bytes 0
        --dense-hint-bytes 65536 --hint-cache on
        --catalog-format prepared-binary --omit-empty --source-bindings envelope
        --fanout-pipeline auto --ram-writeback on --catalog-retirement auto
        --catalog-restore reuse)

/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/idax-basic --stage smoke branch \
  --systems native --rounds 1 "${common[@]}"

/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/idax-kasan --profile kasan \
  --stage smoke startup-lifecycle branch checkpoint-faults \
  --systems native --rounds 1 "${common[@]}"
```

`lightweight-k1`、`lightweight-k2-c1/s1/c7/s7` 和 `lightweight-k3` 是范围、连续/分散映射及多代增量共享的机制检查入口；参数由同一 L1 运行器提供。它们的保存数据集中在[机制数据索引](../../idaxfs/performance/data/mechanisms/README.md)。

## 已完成的验证

最新实现的机制验证包含 60 个正常样本与 4 个 KASAN/lockdep 阶段，覆盖 smoke、startup-lifecycle、branch 和 checkpoint-faults。后端 28 项检查通过。验证及矩阵记录见 [validation.json](../../idaxfs/performance/data/mechanisms/README.md)、[matrix.json](../../idaxfs/performance/data/mechanisms/README.md)。

最新 Agent 比较包含 72 个正常样本、36 个详细 I/O 样本；18 场景全部覆盖。原命令和终态文件逐字节相等，全部 trace 调用完成分类。恢复数据包含 396 条 child 记录，切点数据包含 192 条记录（含保留的历史样本和详细回放）。见 [audit.json](../../idaxfs/performance/data/README.md)、[coverage.csv](../../idaxfs/performance/data/coverage.csv)。

此次文档和目录整理的源码、依赖、补丁与运行检查统一保存在维护记录（本地 `../results/maintenance/20261203-consolidation/`）。KASAN、lockdep 和详细 tracing 用于功能检查或独立诊断；正式耗时、CPU 和内存取未跟踪的正常样本。
