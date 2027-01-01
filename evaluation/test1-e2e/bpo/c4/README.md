# C4 · 可逆分片

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/c4.jsonl) · [回放图](../../../workloads/graphs/bpo/c4.json) · [任务与终验](../../../workloads/tasks/c4/contract.py)

T5 和 T9 保留相同版本的打包分片。三路复制并解码约 301 MiB 的分片，一路直接提交。零工具路径仍有产物检查和终验。

五个终点均通过。终验用 9,898 个文件完整往返，检查单文件和目录限制，逐项核对恢复后的树摘要。该输入来自完整登记，导出时核对整份清单，只计 BPO。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify c4
~~~
