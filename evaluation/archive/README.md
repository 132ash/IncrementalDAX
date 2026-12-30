# 历史实验与复算入口

当前的采样、构图和对照见 [test1-e2e](../test1-e2e/README.md)。这里保存仍有对应图集、回执或已验证安装的早期实现。旧批次继续使用原登记、模型身份、图摘要和开关。

| 需要复查的历史工作 | 实现与输入 |
| --- | --- |
| test1-e2e 迁移和旧调度 | [历次目录验收](test1-e2e.md) · [当前进度](../test1-e2e/ACCEPTANCE.md) |
| GPT / Flash 的受控多分支、固定策略 EPCC、早期探索与人工受控图 | [归档代码](workloads/) · [历史任务和图集](workloads/README.md) · [分支命令](../docs/branching.md) |
| 旧 Codex CLI 回执 | [客户端与隔离记录](workloads/codex_provider.py) · [账本](workloads/codex_ledger.py) · [批次说明](../../improvements/rollouts/CODEX.md) |
| 旧检查点、内容重叠、写入者、未保存分支和所有权报告 | [报告实现](checkpoint/) · [命令对照](COMMANDS.md) |
| 初期集成后备安装 | [build_integrated](setup/build_integrated.py) · [依赖顺序](../setup/README.md#缺失安装时) |
| 五系统实验设计与历史结论 | [原设计](../docs/README.md) · [阶段索引](../../improvements/README.md) · [路径对照](../../improvements/REFERENCES.md) |

## 历史回归

[旧采样与构图](workloads/tests/)保留父链、冻结身份、失败回执和错误重试检查。[检查点报告](checkpoint/tests/)保留版本、分支归因、物理副本和回收边界检查。旧任务命令矩阵、展示和已停用客户端的参数组合已从回归中移除。

`evaluation/run.sh test history` 一并核对上述机制和 improvements 中的构建、计量及共享检查。只复查本目录时在仓库根执行以下命令。

~~~bash
/usr/bin/python3 -EB -m pytest -q -p no:cacheprovider --import-mode=importlib evaluation/archive
~~~

## 为什么部分文件保留原路径

- [历史图和摘要](../workloads/graphs/)受图清单、检查点片段和旧回执引用。`evaluation/run.sh check` 仍按原身份读取。复查单个旧图用 [view 与 replay](COMMANDS.md)。
- [构建链](../setup/README.md)和[内核探针](../checkpoint/probes/README.md)的路径与内容参与安装身份计算。Maven 的 clear 清单引用 evaluation 下 34 项输入。其余历史构建仍有显式开关或历史清单依赖。
- [各任务目录](../workloads/tasks/)里的 `legacy.py`、`explore.py`、`reference.py` 分别服务原有任务、探索和可核验的参考实现。旧调度入口位于本目录，任务代码按题目统一维护。
- [阶段记录](../../improvements/README.md)保留旧批次验收、失败证据和只读计划。原始日志、VM 镜像及私有轨迹继续放在仓外。

只复算时，沿用统一命令下的对应子命令。旧图不参与新批次的整批冻结或系统对照。
