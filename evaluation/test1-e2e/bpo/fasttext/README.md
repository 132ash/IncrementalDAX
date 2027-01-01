# fastText · Yelp 文本分类

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/fasttext.jsonl) · [回放图](../../../workloads/graphs/bpo/fasttext.json) · [任务与终验](../../../workloads/tasks/fasttext/contract.py)

T16 后两路读取父代转换的文本并分别重训。T21 后两路复制和验证全量模型。五个终点产生两种模型内容。

交付模型均小于 150 MiB，私有集 P@1 均低于 0.62，终验 0/5。保留全部训练、提交及验证开销。私有数据仅由导出程序校验并交付给终验器。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify fasttext
~~~
