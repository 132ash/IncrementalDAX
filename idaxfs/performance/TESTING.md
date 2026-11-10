# 执行与验证

本轮先更新脚本和文档。以下测量命令留待下一轮执行。

## 1. 准备当前构建和完整源码

在 `incremental-dax/` 下执行。构建过程见[构建说明](../docs/details/build.md)，对照后端见 [AgentENV](../docs/details/agentenv.md)。使用 basic 内核和 release 二进制。

```bash
source env.sh
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
bash linux/env/build-kernel.sh basic
cargo build --release --features ublk --bins
```

`build/agent-sources/{prettier,sphinx,xarray}` 放置对应 Git 仓库，需包含下表提交。已有 Prettier fixture 可自动从 `build/prettier-6604/testbed` 读取。准备源码只需要仓库文件。

| 任务 | 仓库 | 使用的提交 |
| --- | --- | --- |
| Prettier | `prettier/prettier` | `affa24ce764bd14ac087abeef0603012f5c635d6` |
| Sphinx | `sphinx-doc/sphinx` | `2e506c5ab457cba743bb47eb5b8c8eb9dd51d23d` |
| Xarray | `pydata/xarray` | `45c0a114e2b7b27b83c9618bc05b36afac82183c` |

例如补齐本机尚缺的两个仓库：

```bash
mkdir -p build/agent-sources
git clone https://github.com/sphinx-doc/sphinx.git build/agent-sources/sphinx
git clone https://github.com/pydata/xarray.git build/agent-sources/xarray
```

运行器使用 `git archive` 导出指定提交，生成相同 ext4 输入和普通文件系统上的字节参考结果。完整应用、依赖安装、构建和测试框架均不进入负载。

## 2. 预览与脚本检查

```bash
python3 performance/scripts/run.py --dry-run
python3 -m unittest discover -s performance/scripts/tests -v
```

预览只输出命令、配置和执行顺序。单元测试检查计划覆盖、汇总和计量逻辑。

## 3. 正式运行与汇总

```bash
python3 performance/scripts/run.py --output performance/results/agent-files-20261110
python3 performance/scripts/report.py performance/results/agent-files-20261110
```

输出目录须为新目录。只选择某个场景时使用 `--apps sphinx --vms 4`；正式报告采用默认 5 轮计时和 3 轮内存观测。失败记录保留，修复后以新批次重新执行对应场景。

运行器持有测量锁和根盘共享锁，保存环境，按需加载本项目 KVM 模块，并在退出时恢复原 KVM 版本、KSM、调频与控制器亲和性。每组关闭 VM、后端和池，保留日志，再清理运行盘。当前版本 KVM 构建位于 `build/host-kvm/`。

## 4. 验收

- 相同条件的两个系统、轮次、VM 数和命令覆盖齐全。
- 命令输出与普通文件系统参考结果逐字节相同；编辑文件和复现输入内容一致。
- 生产者退出后分别打开两代持久快照，执行 `e2fsck -fn` 并读回文件。
- 正式计时与内存观测分别汇总；一个 4 VM 组作为一个重复样本。
- 清理记录和环境恢复记录通过，汇总脚本才生成正式对比表。

脚本职责、结果目录和原始记录见 [scripts/README.md](scripts/README.md)。旧微基准的复现入口保存在[历史方法](history/20261109/TESTING.md)。
