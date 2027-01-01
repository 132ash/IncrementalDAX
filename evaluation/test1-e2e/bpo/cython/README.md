# Cython · pyknotid 扩展

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/cython.jsonl) · [回放图](../../../workloads/graphs/bpo/cython.json) · [任务与终验](../../../workloads/tasks/cython/contract.py)

T16 和 T25 分别保留初次安装和修改源码后再安装的状态。侧枝验证原生扩展、重装和原地构建。主干 T6 参考过预置仓库历史。

五个终点均通过。`b1p0` 的 T3 用两次 `sed -n` 读完整个输入，分别显示前 80 和 120 行，预期退出码为 0。见[函数输出核验](../../../workloads/tasks/cython/functions.py)。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify cython
~~~
