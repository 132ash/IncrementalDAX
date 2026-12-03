# 基线与存储依赖

| 目录 | 用途 | 说明 |
| --- | --- | --- |
| `AgentENV/` | Firecracker 沙箱、OverlayBD 存储与 IDAX 的 Rust 依赖 | [基线说明](../docs/moti/baselines/agentenv.md) |
| `TrEnv-X/` | 共享基础文件层与快照内存的 microVM 基线 | [基线说明](../docs/moti/baselines/trenvx.md) |

两个目录是 Git 子模块。项目根目录的 `.gitmodules` 记录远端地址，
子模块指针记录版本。IDAX 的 AgentENV 存储改动保存在
[依赖补丁](../idaxfs/dependencies/README.md)中。

```bash
git submodule update --init baselines/AgentENV
/usr/bin/python3 idaxfs/dependencies/prepare_agentenv.py
git submodule update --init baselines/TrEnv-X
```
