# AgentENV 存储依赖

发布分支将 `baselines/AgentENV` 固定到远端已有的提交
`6c67f92afb8e697bd4d5eb1715864119c1e10c5d`。
`agentenv.patch` 保存 IDAX 所需的原位封层、来源 FD、共享块索引、
驻留范围和 durable I/O 实现，包含本地新增的存储源文件。

在仓库根目录执行：

```bash
git submodule update --init baselines/AgentENV
python3 idaxfs/dependencies/prepare_agentenv.py
```

脚本先检查补丁是否已应用，再核对基线并执行 `git apply --check`。
重复运行不会重复修改源码。构建入口见[构建说明](../../docs/implementation/03-build-and-environment.md)。
