# 轨迹与任务输入缺口

由任务清单和来源记录生成。公开条数独立于同策略在线采样。本机缓存检查使用 `python3 tools/task_inputs.py`。

| 任务 | 公开 / 历史 | 已锁定上传文件 | 执行前尚需补齐 |
| --- | ---: | ---: | --- |
| `SQLite_494` | 0 / 0 | 1 | 待 VM 验收 |
| `apache__logging-log4j2` | 4 / 0 | 0 | original OCI export, jdk.tar, maven.tar, maven-repo.tar |
| `build-cython-ext` | 16 / 0 | 0 | 待 VM 验收 |
| `build-pov-ray` | 16 / 0 | 0 | pytest-runtime.tar, Pillow, numpy, scikit-image |
| `caffe-cifar-10` | 16 / 0 | 0 | pytest-runtime.tar |
| `compile-compcert` | 16 / 0 | 0 | pytest-runtime.tar, compcert-sources.tar |
| `count-dataset-tokens` | 16 / 0 | 5 | 待 VM 验收 |
| `django__django-16819` | 11 / 0 | 0 | 待 VM 验收 |
| `duckdb__duckdb-23413` | 1 / 0 | 0 | OCI manifest |
| `hf-model-inference` | 11 / 0 | 4 | 待 VM 验收 |
| `large-scale-text-editing` | 16 / 0 | 5 | 待 VM 验收 |
| `matplotlib__matplotlib-24177` | 11 / 0 | 0 | 待 VM 验收 |
| `mozilla__pdf.js-20957` | 1 / 0 | 0 | 待 VM 验收 |
| `prettier__prettier-6604` | 0 / 7 | 0 | 待 VM 验收 |
| `pydata__xarray-6992` | 11 / 7 | 0 | 待 VM 验收 |
| `reshard-c4-data` | 11 / 0 | 0 | 待 VM 验收 |
| `sphinx-doc__sphinx-7590` | 10 / 7 | 0 | 待 VM 验收 |
| `train-fasttext` | 16 / 0 | 0 | pytest-runtime.tar, private_test.txt, fasttext |
| `write-compressor` | 16 / 0 | 0 | pytest-runtime.tar |

镜像、启动、网络隔离、准备阶段、分支重读和终态验收仍需逐任务在真实 VM 中确认。
没有足够的合格分叉点时保留实际规模。禁止用公开或历史轨迹补足同策略样本数。
