# Xarray · Dataset.reset_index

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/xarray.jsonl) · [回放图](../../../workloads/graphs/bpo/xarray.json) · [任务与终验](../../../workloads/tasks/xarray/contract.py)

T23 后四路从同一份失败回归脚本恢复。使用 `xarrayclean` 镜像和 `9592ce0b` 限深图。`b0p2` 的 T9 查找 dataset.py 限深 7，搜索 Python 文件与补丁限深 5。两段搜索之外的操作和预期反馈不变。

五个终点均通过，覆盖索引、辅助坐标、多层索引及部分删除。见[只读管道核验](../../../workloads/tasks/xarray/pipeline.py)。A 以 32 GiB 上限独立补测，S、I 沿用同一限深图的已验收回执。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify xarray
~~~
