# Maven · Log4j2 离线构建

[六题主表](../README.md) · [采样轨迹](../../../workloads/trajectories/bpo/maven.jsonl) · [回放图](../../../workloads/graphs/bpo/maven.json) · [任务与终验](../../../workloads/tasks/maven/contract.py)

T5 后两路各自排查依赖与插件。T17 后两路先验证继承的类，再清理重编。区分预装压缩包、运行时解出的工具链和分支新编译的类。

五个终点均通过。终验检查 `smoke.sh LEVEL ID` 的日志格式、行数、参数替换、退出码和空错误输出。T18 的诊断顺序和 T33 的编译耗时按登记规则核对。

[整图成本](cost.csv) · [内存与读取](memory.csv) · [保存点](saves.csv) · [回执来源](source.json)

~~~bash
evaluation/run.sh e2e verify maven
~~~
