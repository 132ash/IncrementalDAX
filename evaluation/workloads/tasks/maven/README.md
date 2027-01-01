# Maven · Log4j2

[当前回放](../../../test1-e2e/bpo/maven/README.md) · [主干与侧枝](../../trajectories/bpo/maven.jsonl) · [冻结图索引](../../graphs/bpo/maven.json)

[任务协议](contract.py)要求离线构建 API 和 Core，用 `smoke.sh` 输出参数化日志。[进程与反馈配置](settings.py)固定输入、进程上限和 Maven 参数。实际图从 T5、T17 分别恢复两路，覆盖依赖排查与重编。

主干来源由[派生规则](../../common/sampling/derived.py)校验。当前系统结果使用[公共回放入口](../../REPLAY.md)，[任务测试](tests/)按需使用 `evaluation/run.sh test maven`。
