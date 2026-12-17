# 稀疏文件封存对照原型

本地研究实现用于检查 pmem 映射、稀疏层索引、写隔离与封存语义。它不能代表原论文实现的绝对性能。当前 Django / Ruff 的成本组未使用它。旧 PDF.js / Cython 六图的上游计时口径与当前实验不同，已撤下对应驱动和明细。

保留 [VMM 构建](src/build.py)、[分层设备](src/layers.rs)、[封存索引](src/index.py)、[VM 适配](src/backend.py)、[存储单测](tests/test_layers.py)和[离线烟测](tests/smoke.py)。离线单测使用 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation/shale/tests`。后续原位接管的判定条件见[计划](../../improvements/page-cache-ownership/README.md)。
