# 评测入口

当前数据覆盖 Maven、fastText、C4、Cython、Xarray 和 PDF.js。见[六题三图主表](test1-e2e/README.md)与[回放经验](workloads/REPLAY.md#六题三图回放经验)。

| 目录 | 维护内容 |
| --- | --- |
| [setup](setup/README.md) | 安装、镜像制备、宿主与内存准入 |
| [workloads](workloads/README.md) | 六题的采样、工具轨迹、构图、回放与测试 |
| [AgentSandboxBench](AgentSandboxBench/README.md) | VM 运行时、观测与清理 |
| [test1-e2e](test1-e2e/README.md) | 三系统实测结果、分析与验收 |
| [test2](test2/README.md) | 固定整组预算下的多图并发与部署密度，见[执行与验收](test2/ACCEPTANCE.md) |

~~~bash
evaluation/run.sh check
evaluation/run.sh test
evaluation/run.sh test e2e
evaluation/run.sh e2e asi-summary
evaluation/run.sh e2e asi-memory xarray
~~~

复算原始回执和重跑系统见[回放指引](workloads/REPLAY.md)。新采样单独按[采样流程](workloads/SAMPLING.md)登记。私有输入、批次和运行层放在仓库外。
