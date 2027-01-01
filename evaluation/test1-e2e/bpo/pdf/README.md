# PDF.js · 字体切换与文本合并

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/pdf.jsonl) · [回放图](../../../workloads/graphs/bpo/pdf.json) · [任务与终验](../../../workloads/tasks/pdf/contract.py)

T63 后两路重建并做负对照。T69 后两路继续调整源码与测试，比较 Jasmine 和项目入口。四路均使用父代安装树。

主干通过，四条侧枝各通过 1/3 项，整图终验 1/5。A 回执只在 T38、T63 对已登记的 Browserslist 跨月提示做[逐行核验](../../../workloads/tasks/pdf/browserslist.py)。执行 `evaluation/run.sh e2e pdf-timing` 可从私有回执按主干和四路拆分墙钟时间，重叠区间不可相加。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify pdf
~~~
