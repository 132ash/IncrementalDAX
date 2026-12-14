# AgentENV 存储依赖

从仓库根运行 `python3 idaxfs/dependencies/prepare_agentenv.py`。脚本根据[共同来源锁](../../IDAX_sandbox/config/sources.lock.json)获取 AgentENV `0d9027e3`，将 [agentenv.patch](agentenv.patch) 应用到独立的 `idaxfs/vendor/agentenv/`。该补丁包含原位封层、来源 FD、共享块索引、驻留范围和持久化 I/O。沙箱集成代码只进入沙箱的集成构建。

指定 `IDAX_INPUTS` 可以从离线输入目录准备源码。已有树与来源不符时先另行保全原目录。详见[构建指南](../../docs/implementation/03-build-and-environment.md)。
