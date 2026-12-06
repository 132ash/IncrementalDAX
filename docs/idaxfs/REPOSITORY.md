# 仓库结构与发布规范（Repository Policy）

为了保持 Git 仓库轻量、可审查且不包含构建产物或敏感凭证，**IncrementalDAX** 对分支结构、入库文件大小和历史记录执行严格规范。

## 1. 仓库顶层布局

`main` 分支按职责划分为四个核心目录：
- `idaxfs/`：IDAX 核心 Rust 存储服务、Linux/QEMU 补丁、单元测试与性能实验框架；
- `moti/`：研究动机实验脚本、固定工作负载定义与结果摘要；
- `baselines/`：基线系统子模块（`AgentENV`、`TrEnv-X`），子模块必须指向远端已存在的提交；对 `AgentENV` 的配套修改以依赖补丁形式保存在 `idaxfs/dependencies/` 中，不直接污染子模块仓库；
- `docs/`：完整技术架构、评估报告与实验文档。

## 2. 单文件大小上限与检查命令

- **硬性上限**：整个仓库任意单个 Git 文件对象大小不得超过 **`1 MiB`**。
- **检查范围**：不仅检查当前工作树，还必须覆盖待发布分支的**全部 Git 历史**。
- **校验命令**（提交或发布前必跑）：

```bash
python3 idaxfs/scripts/check_git_contents.py --all-history
```

## 3. 实验数据白名单与禁止入库清单

### 允许入库的数据白名单（`idaxfs/performance/data/`）
仅允许提交以下汇总型、轻量级结果与图表文件：
- `README.md`
- `summary.csv`
- `coverage.csv`
- `contract.json`
- `comparison.png` / `comparison.svg`
- `mechanisms/README.md`

### 严禁入库的内容
- **构建与运行产物**：`build/`、`target/`、`runtime/`、`results/`、第三方 vendor 源码、实验归档包、VM 磁盘镜像以及逐点原始 TSV 日志；
- **配置与敏感凭证**：`.aws/`、`.env` 以及任何包含密钥或私密路径的本地配置文件。

`idaxfs/improvement/IDAX-next/` 和 `idaxfs/improvement/round3/` 的直接子级 Markdown 计划和反馈报告属于可审查文档，允许入库；这些目录中的原始测量、二进制和其他生成内容仍被排除。文档同样受 1 MiB 上限约束。

性能汇总以 `series` 区分实现和测量批次。`summary.csv` 保存各批次的中位数与范围，`coverage.csv` 记录实际覆盖，`contract.json` 关联实现快照、配置和原始路径。逐次表格及核对记录（包括 `current-samples.csv`、`current-audit.json`）保存在本地。

## 4. 历史清理规范

如果大文件或禁止入库的数据不慎进入提交历史：
1. 定位包含目标文件对象的全部提交，确定待清理历史范围；
2. 在一个**独立的发布副本**中执行 Git 历史重写清理，并用 `check_git_contents.py --all-history` 核对；
3. 确认检查通过后再推送发布分支。
