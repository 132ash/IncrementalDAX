# 固定 Agent 输入

`prettier-6604.json`、`sphinx-7590.json` 和 `xarray-6992.json` 保存任务镜像信息、命令、环境与预期结果。调用 `performance/scripts/sparse_agent_images.py`、`sparse_agent_prepare.py` 或 `sparse_agent.py` 时使用 `--inputs benchmarks/fixtures/sparse-agent`。

`xarray-training.json` 保存最终文件布局使用的 1,523 个文件及其训练范围，来自原内存优化训练记录。它只提取 `memory_layout.py` 与 `memory_fixture.py` 使用的 `common_cache.instances[0].files` 中 `file/ranges` 字段，内容保持一致：

```bash
python3 performance/scripts/memory_layout.py \
  --source build/sparse-agent-fixtures/xarray-6992/base.ext4 \
  --training benchmarks/fixtures/sparse-agent/xarray-training.json \
  --output build/memory-layout-recheck --mode files
```

镜像、清单、打包盘和文件树放在 `build/`。旧下载、准备日志和历史测量已删除，当前保留范围见[数据索引](../../../performance/data/README.md)。
