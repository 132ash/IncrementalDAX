# 应用采样与回放

统一入口是 [run.sh](run.sh)。[当前任务与图](workloads/README.md) · [构建与前提](setup/README.md) · [开关](../improvements/STATUS.md) · [最近验收](../improvements/handoff/results/ACCEPTANCE.md)

## 从问题选择入口

| 要做的事 | 命令 | 代码归属 |
| --- | --- | --- |
| 选任务、采样和冻结 | `sample`、`freeze` | [workloads](workloads/README.md) 固定题目、镜像、操作图和预期反馈 |
| 在不同后端重放整张图 | `replay` | [workloads/runner](workloads/runner/README.md) 执行同一组命令、分叉与等待 |
| 查保存慢在哪里、交接后 RAM 是否重复存页 | `diagnose`、`report` | [checkpoint](checkpoint/README.md) 从同一张图取短片段，复用上述执行器并增加观测 |
| 定版对比 | `suite`、`report` | 同一片段关闭诊断抽样后，比较创建时间、内存和 I/O |

例如，Django 只采样一次。整图回放使用 39 次工具调用和 7 次保存。分析交接只取两个保存点和两个后继，再核对写入的文件版本、DAX 来源和 RAM 正文。诊断片段与成本片段各有固定摘要。

## 日常只运行一次离线检查

在仓库根执行以下命令。无需 sudo、VM、网络和模型凭据。

~~~bash
evaluation/run.sh test
~~~

这 10 项检查覆盖[图和命令入口](workloads/tests/test_entrypoint.py)、[片段、开关与恢复](checkpoint/tests/test_checkpoint_run.py)。其中已包含 `check`。只想查看三张图和四条片段的摘要时，直接用 `evaluation/run.sh check`。实际启动 VM 前另需核对构建与本地镜像。

修改某个模块时，用 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider 文件或目录` 选择相关检查。无需每次运行全部测试。

| 改动 | 按需选择 |
| --- | --- |
| 采样、冻结、反馈、DAX 或 RAM 链核验 | [workloads/tests](workloads/tests/) |
| 页归属、ZERO 与继承、冻结 I/O、统计配对 | [checkpoint/tests](checkpoint/tests/) |
| 宿主缓存、资源释放、网络隔离、持久 shell | [AgentSandboxBench/tests](AgentSandboxBench/tests/) |
| 复算上次交接的表格或重读数据 | [improvements/handoff/tests](../improvements/handoff/tests/) |

## 在实验机准备独立批次

使用[已验证构建](setup/README.md)和已锁定的本地 registry。下列命令共用一个 shell，批次参数用绝对路径。`init` 要求新目录。`prepare` 创建或核对本批镜像缓存，放在计时之外。已有冻结图回放不访问模型。若本机缺少输入，先看[输入准备](workloads/README.md)。

~~~bash
run="$PWD/evaluation/run.sh"
batch="/data/idax-$(date +%Y%m%d-%H%M%S)-$$"
"$run" init "$batch"
"$run" prepare "$batch" C django
~~~

## 开发时按问题选择最小对照

当前实现的短图是写回后交接。检查 RAM 去重时仅需下列 Django 对照。`diagnose` 依赖与实验 guest 同版的 `next_io.ko`。每个单元使用唯一目录，禁止复用失败目录。验证回退时才加 `django fault`。定位冻结时用 Ruff 的 `W` 和 `B`，组合时增加 `TB`。

~~~bash
"$run" diagnose "$batch" django W
"$run" diagnose "$batch" django T
"$run" report "$batch" "$batch/tables" --partial
~~~

部分报告用于诊断。检查 `targets.csv`、`pages.csv`、`next_io.csv` 和 `cuts.csv`。D 还需要新增原页身份、撤写、跨进程持有与免写回证据，当前工具不提供 D 开关。不要为开发中的每次修改重跑全表。

## 需要完整图时

`replay` 接受冻结图名或已脱敏图的绝对路径，指定 A / S / M / C。默认保留录制等待，`--cap` 设整组 GiB 上限。相同图和后端换参数时新建批次。单次结果位于 `$batch/replay/<图名>/<组>/result.json`，独立于短图套件。

~~~bash
"$run" prepare "$batch" ASM django
"$run" replay "$batch" django-patr M --cap 4
"$run" replay "$batch" django-patr C --cap 4
~~~

## 定版后的成本对照

仅在需要重做定版对照时使用。`suite` 先检查六个诊断单元，锁定构建、参数、图和输入，再对 Django 与 Ruff 分别执行 A、M、C、W、TB。每格只采首份有效结果。以下从新批次开始，已完成的有效诊断不要重复执行。

~~~bash
"$run" prepare "$batch" ACM django ruff
for cell in django/W django/T django/fault ruff/W ruff/B ruff/TB; do
    "$run" diagnose "$batch" "${cell%/*}" "${cell#*/}" || break
done
"$run" suite "$batch"
"$run" report "$batch" "$batch/tables" --preserve-mounts
~~~

最后一条在删除运行目录前固化挂载证据。先核对反馈、构建、资源释放和回执，再清理本批临时文件。新结果写入 `improvements/<阶段>/results/`。已有数据按[复算说明](../improvements/handoff/results/MEASUREMENTS.md)处理。

## 支持目录

- [setup](setup/README.md) 管理实验构建和内核模块。[AgentSandboxBench](AgentSandboxBench/README.md) 提供 VM 服务及宿主测量。[页探针](checkpoint/probes/README.md) 随保存和恢复诊断维护。
- [shale](shale/README.md) 是独立稀疏文件对照，按需运行。历史重读复算 `behavior` 由[交接阶段脚本](../improvements/handoff/scripts/behavior.py)提供。

`optimization/` 只原址保留[长程实验计划](optimization/README.md)与[受保护的后续计划](optimization/opt19/NEXT_PLAN.md)。其中的命令与链接属于编写时的目录结构。[现行位置](../improvements/REFERENCES.md)单独维护。
