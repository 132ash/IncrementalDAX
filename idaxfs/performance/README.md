# 增量 DAX 性能优化

这里按轮次保存性能优化和对照评估。每轮包含自己的测试脚本、文档和原始结果，编号表示工作顺序。

| 轮次 | 类型 | 目标与主要结果 |
| --- | --- | --- |
| [01 · 增量 checkpoint](01-incremental-checkpoint/README.md) | 实现优化 | 增量映射、批量绑定、合并写回与索引读取；主配置耗时 **651.8 → 107.6 ms** |
| [02 · OverlayBD 对照](02-overlaybd-comparison/README.md) | 对照评估 | 文件系统 checkpoint 额外约 **80 ms**；同来源页跨 VM 共享；冷读更快，热 pread/COW 更慢 |

想了解当前性能结论，先读 [02 轮结果总结与分析](02-overlaybd-comparison/docs/SUMMARY.md)；想了解已完成的优化，先读 [01 轮改动点](01-incremental-checkpoint/docs/CHANGES.md)。

下一轮实现按 [A14 OverlayBD 原文件封层与增量 DAX 映射计划](../steps/A14/README.md) 开展，重点测量异步准备、批量交接和统一整页层的成本与收益。原型和功能验收保存在 `steps/A14/`，开发后的性能对照使用预定的 `03-resident-write-cache/`。

## 每轮目录结构

```text
NN-short-topic/
├── README.md             # 本轮摘要与阅读入口
├── scripts/              # 测试、分析、guest 脚本及 C/Rust 辅助源码
├── docs/
│   ├── PURPOSE.md        # 目的：问题、目标与衡量指标
│   ├── CHANGES.md        # 改动点：前后行为、原因与代码入口
│   ├── TESTING.md        # 如何测试：环境、命令、输出与依赖
│   ├── SUMMARY.md        # 结果总结和原因分析
│   ├── DETAILS.md        # 详细实现、测量定义与流程
│   ├── RESULTS.md        # 原始数据生成的完整结果表
│   └── VALIDATION.md     # 正确性检查及通过/失败记录
├── results/              # JSON、日志、环境、原始证据和索引
└── assets/               # 按需保存基线补丁等复现材料
```

01 轮另有 `docs/BASELINE.md`，说明如何构建优化前版本。02 轮复用 01 轮的计时与 guest 辅助代码，依赖在其 `TESTING.md` 中列出。

## 后续轮次的组织方式

每次优化新建一个 `NN-short-topic/`，按上面的文件职责记录，随后在本页追加索引。一次包含多个互相关联改动的优化保存在同一轮，对照评估可单独成轮并注明类型。

文档先写结论和原因，再给测试条件与数据；详细算法和计时定义放入 `DETAILS.md`。命令默认以 `incremental-dax/` 为工作目录，需要其他目录时在命令块中标注。测试源码位于 `scripts/`，Rust 入口同步登记到项目 `Cargo.toml`；分析脚本从本轮 `results/` 读取并生成 `docs/RESULTS.md`。

正式性能样本放在 `results/matrix/`，试跑、正确性检查和目录迁移 smoke 使用单独子目录。结果连同环境和版本一起归档；新测量使用新的目录或先归档上一批，保留各批次对应关系。大镜像、运行磁盘和二进制继续存放在项目的 `runtime/`、`build/`、`target/`。

现有原始结果保留当时记录的路径和摘要；当前运行入口以各轮 `TESTING.md` 为准。
