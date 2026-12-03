# Git 发布内容

Git 保存源码、内核与 QEMU 补丁、测试输入、复现脚本、设计文档、
结果报告及小型汇总数据。整个仓库的单个文件对象上限为 1 MiB，
检查范围包含待发布分支的全部历史。

项目以 `main` 为远端入口，分为 `idaxfs/`（文件系统）、`moti/`（动机实验）、
`baselines/`（基线子模块）和 `docs/`（两部分文档）。源码历史统一使用这套路径。

`idaxfs/performance/data/` 发布清单为：`README.md`、`summary.csv`、
`coverage.csv`、`contract.json`、`comparison.png`、`comparison.svg`
及 `mechanisms/README.md`。逐工具、逐样本、逐切点数据和诊断记录保留在
本地，运行[复算脚本](../../idaxfs/performance/TESTING.md)可以重新生成。

`idaxfs/` 下的 `build/`、`target/`、`runtime/`、`results/`、上游 vendor 源码、
历史 improvement 阶段、实验归档、磁盘镜像和编译产物不进入 Git。
数据发布规则采用白名单，新增详细表格默认留在本地。

`moti/results/` 发布 Markdown 报告及 Exp1 AgentENV 报告使用的两张 SVG 图。
逐点 TSV、运行指针、锁文件和 raw 记录保留在本地。`.aws/`、`.agents/`、
`.codex/`、`deepseekAPI`、`.env`、密钥文件和演示文稿等本地配置与导出文件
同样从发布历史中排除。

AgentENV 配套改动以[依赖补丁](../../idaxfs/dependencies/README.md)保存，子模块
指向远端已有提交。全新 checkout 先初始化子模块并应用补丁，再构建 IDAX。

在仓库根目录检查待推送分支的全部历史：

```bash
python3 idaxfs/scripts/check_git_contents.py --all-history
```

检查器遍历提交树并读取 Git 对象类型与大小，不读取原始实验数据。
已经提交过的数据需要从发布分支历史中移除；新增删除提交或修改
`.gitignore` 不会移除旧提交引用的对象。历史清理在独立发布副本中进行，
原工作区、原分支和本地数据继续保留。
