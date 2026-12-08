# 集成补丁顺序

1. `agentenv-native-input.patch` 保存 M1 使用的 AgentENV 本地 native 存储输入，包括 radix 索引、驻留读取和相关正文 I/O 改动。基线为子模块提交 `29360d3d8bbecaef69ace0d0077cb59b94fb0f15`，由 `scripts/prepare.py` 自动重放到隔离副本。
2. `guest-discovery.patch`、`firecracker.patch`、`storage.patch`、`agentenv.patch` 标明本轮的内核发现层、VMM、存储物化和 AgentENV/repository 集成位置，分别由对应 `scripts/apply-*.py` 生成。

新增模块位于 `src/`，由生成脚本复制到 vendor；补丁本身不包含这些模块的重复副本。请使用 `scripts/build.sh` 的顺序，不要仅应用一个补丁后直接构建。原始子模块和 IDAX 工作树不会被生成脚本 reset。
