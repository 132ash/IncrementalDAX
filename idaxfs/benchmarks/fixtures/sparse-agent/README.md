# 固定 Agent 输入

`prettier-6604.json`、`sphinx-7590.json` 和 `xarray-6992.json` 保存任务镜像信息、命令、环境与预期结果。调用 `performance/scripts/sparse_agent_images.py`、`sparse_agent_prepare.py` 或 `sparse_agent.py` 时使用 `--inputs benchmarks/fixtures/sparse-agent`。

旧版内存布局实验已退役。如需核对当时的 1,523 个文件及训练范围，可在仓库根运行 `git show ba5f5826:idaxfs/benchmarks/fixtures/sparse-agent/xarray-training.json`。

镜像、清单、打包盘和文件树放在 `build/`。旧下载、准备日志和历史测量已删除，当前保留范围见[数据索引](../../../performance/data/README.md)。
