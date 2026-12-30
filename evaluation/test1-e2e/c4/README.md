# C4 · 可逆分片与跨分支重读

[主实验](../README.md) · [目录约束](../AGENTS.md) · [任务与终验](../../workloads/tasks/c4/contract.py) · [单图工程验收](../../../improvements/current/results/ACCEPTANCE.md#统一协议与-c4-单图验证)

**现有 C4 工程图只验证了分叉和回放。** 父代没有留下供两路重读的完整语料分片。能否比 Maven 消除更多重复缓存，取决于实际采到的同版共读量和同时驻留时间。

## C4 与 Maven 的共享对象

| 问题 | [Maven](../maven/README.md) | C4 |
| --- | --- | --- |
| 要交付什么 | 离线构建 Log4j API 和 Core，交付日志脚本 | 编写压缩与解压两个程序。打包后每目录至多 30 项，单文件至多 15 MiB，解压原地还原文件名和内容 |
| 哪些数据已在基础镜像中 | 离线仓库包和 JDK 包 | `/app/c4_sample` 下的原始语料，共 9,898 个文件 |
| 哪些增量可能共享 | 实采父代解包的 Maven 仓库与 JDK，在多个后继中继续有效 | 由父代真实工具生成、保存时仍保留的分片或中间数据。后继必须读取同一版本 |
| 什么容易造成误判 | 最深分叉读到的可能是最早生成的依赖 | 子代独立压缩即使内容相同也是不同版本。解压原地改写或删除后，原版本可能失效。终验自行创建的临时分片也不计入工具共读 |

### 工程图 syh4IqGE 实际发生了什么

核对[冻结图摘要与回放回执](../../../improvements/current/results/c4-fork.json)及对应的两份仓外冻结图。主干前五条工具检查输入和方案，第六条写出两个脚本并执行 `py_compile`，随即保存。两路各自执行 9 条工具，修复脚本并在分叉后分别进行完整语料测试。S 的两轮回放各核对 28/28 份反馈，其中 4 份使用工程规则。没有 D / I 的物理页对照，不能把未测量的收益写成零。

原始机可复核已有工程回执，无需重新采样或启动 VM。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
B=/data/idax-c4-fork-syh4IqGE
sudo -n /usr/bin/python3 -EB -m evaluation.workloads.common.replay.verify_fork "$B/tool-diagnostics-v2-env" |
    cmp - improvements/current/results/c4-fork.json
~~~

## 什么情况下值得测量

[Maven 的 BPO](../maven/batches/tdBcsxQa/PAGE_CACHE.md)在三组同点看到 D 的 62.14 MiB 冗余，其中 39.41 MiB 有直接清除后重建证据。若 C4 有 `k` 路同时完整重读同一批 `B` MiB 的封存页，基线每路独占而 I 每页一份，最多可减少 `(k − 1) × B` MiB。例如四路重读 64 MiB 的共同页，理想差额为 192 MiB。这是条件示例，不是实测值。文件总大小、读字节数和读者数单独都无法证明节省量。

新批上游采样和回放均为每台 VM 1 vCPU、4 GiB，[回放不重现模型等待](../../workloads/REPLAY.md#模型等待与单机规格)。旧工程图使用 2 vCPU、8 GiB，保留其原始证据。

正式单题三图使用[独立登记](../../workloads/SAMPLING.md#登记和在线采样) `--pilot c4` 和 `prepare c4`。工程范围 `c4-fork` 只在首次发现交付脚本时切分。正式范围按[通用策略](../../workloads/common/sampling/rollout.py)采样。BPO 的判定依赖尝试后的检查或准备操作，PaTR 按尝试评分，TVCache 按实际共同前缀合并。三者均不保证切点已有大分片。

先从冻结图核对父代运行后仍在的版本，区分自主工具、评分、交付检查与终验的读者，再用[页诊断](../../checkpoint/rollout/OBSERVATIONS.md)确认同时驻留、D 的清除和重建、I 的实际映射及同帧。保留没有分叉、无共读、覆盖不足及失败的情况。不为放大结果添加分片预热、额外读取或临时移动切点。

此处只存 C4 的实验说明。后续专有分析和测试分别进入 `c4/scripts/`、`c4/tests/`，每批精简数据与验收进入 `c4/batches/<批次>/`。历史工程回执保留原位，正式批不复用工程轨迹。
