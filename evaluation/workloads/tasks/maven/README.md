# Maven / Log4j2 实例

[实验与结果](../../../test1-e2e/maven/README.md) · [实采与受控前缀](../../SAMPLING.md#maven-三策略) · [回放规则](../../REPLAY.md#maven-三图回放的附加核对)

任务要求在已有缓存上离线构建 Log4j API 和 Core，交付能按日志级别输出指定内容的 `smoke.sh`。三种策略使用同一个[题面和验收命令](contract.py)。策略独立采集，冻结后保留各自的动作、反馈和父链。

| 环节 | 文件 |
| --- | --- |
| 任务与环境 | [contract.py](contract.py)、[settings.py](settings.py) 固定输入、进程上限、Maven 参数与反馈捕获上限 |
| 在线分支 | [frontier.py](frontier.py) 维护 TVCache 提示、BPO 切点和 PaTR 选择 |
| 受控变换 | [maven_prefix.py](maven_prefix.py) 限定替换片段。[prefix_check.py](prefix_check.py) 在 A 重新执行，[prefix_export.py](prefix_export.py) 离线核账 |
| 早晚两端的受控分叉 | [deep.py](deep.py) 从同批 t4 保留完整构建和终验，按三处独立调查选择构造八路，核对持久 Bash 行号。见[重建方法](../../SAMPLING.md#从准备到交付的八路分叉) |
| 回放补充 | [jvm.py](jvm.py)、[space.py](space.py) 绑定同图的 JVM 标识和可用空间核对记录 |
| 导图与验证 | [tvcache_tree.py](tvcache_tree.py) 生成离线交互树。[测试](tests/)覆盖模型协议、前缀与核验 |
| 历史实现 | [maven_smoke.py](maven_smoke.py) 和 [explore.py](explore.py) 用于原有图集 |

其他题目复用[公共协议](../../README.md)，各自提交题面和检查器。日志时间、JVM 对象和 Maven 工具链的特例只在对应规则下生效。
