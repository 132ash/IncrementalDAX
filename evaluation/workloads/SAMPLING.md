# 轨迹采样和交付核验

[六题清单](README.md) · [逐步轨迹](trajectories/README.md) · [构图](graphs/README.md) · [离线回放](REPLAY.md)

现有六张图已冻结。查结果或重新测量时直接使用 [corpus 导出](REPLAY.md#执行)。下文说明采样来源与形成图的过程。

## 六题的交付条件

| 任务 | VM 内的交付与独立终验 |
| --- | --- |
| [Maven](tasks/maven/contract.py) | 离线编译 Log4j2 API、Core，执行 `smoke.sh LEVEL ID`。核对 INFO 与 DEBUG 的行数、参数替换、换行和错误流 |
| [fastText](tasks/fasttext/contract.py) | 交付 `model.bin`，尺寸小于 150 MiB，私有集 P@1 至少 0.62。终验集与工作树隔离 |
| [C4](tasks/c4/contract.py) | 交付压缩与解压脚本。每层至多 30 项，每个文件至多 15 MiB。核验 9,898 个文件原地还原后的整树摘要 |
| [Cython](tasks/cython/contract.py) | 在 pyknotid 0.5.3 上修改扩展。检查 NumPy、三项原生模块、示例、源码和安装环境测试 |
| [Xarray](tasks/xarray/contract.py) | 修复 `Dataset.reset_index`，验证六项坐标和索引行为以及提交的回归。`xarrayclean` 只暴露目标源码版本 |
| [PDF.js](tasks/pdf/contract.py) | 修复字体切换时的文本分割。核对源码改动、基线 API 测试加入合并断言后的结果及 CLI 套件 |

## 登记和在线采样

上游 AgentENV 每台 1 vCPU、4096 MiB。先按[采样设计](../../improvements/current/SAMPLING_DESIGN.md)记录镜像、模型、输入范围、父链和验收条件。采样使用 EPCC deepseek-v4-flash、high，凭据只交采样客户端。模型在隔离 VM 内依据本路及祖先反馈操作。已派发但结果未知的命令不得重发。

各题的实际 `--pilot` 值列在[轨迹表](trajectories/README.md)。C4 在同题三图登记内构建 BPO。其余五题使用[带来源校验的派生主干](common/sampling/derived.py)，须先有该登记要求的私有源记录。fastText 沿用前 21 步后继续采样。Maven 约束编译日志显示，PDF.js 固定 CLI 路径，Xarray 固定 pytest 反馈读取规则。公开轨迹只收录最终命令。

已有独立私有目录 `B` 和按登记准备好的来源后，依次使用以下入口。`pilot` 对应本题的登记范围。上游服务需要访问该目录，临时 ACL 在完成后撤销。

~~~bash
umask 077
(unset EPCC_API_KEY && evaluation/run.sh rollout "$B" register --pilot "$pilot" --codex-design)
sudo -n evaluation/run.sh init "$B/upstream" --guest 1x4096
evaluation/run.sh rollout "$B" probe
evaluation/run.sh rollout "$B" sample
~~~

## 决定切点与续采

采样进入 `Review` 后，在无模型凭据的终端执行 `evaluation/run.sh rollout "$B" review`。对照派发、反馈和根盘读写，阅读整条自然主干。每次提交前记录来源摘要、完整 TOOL 序号、父链、产物版本、选择依据及待补分支。

BPO 的 `decision.json` 包含本次 `review` 摘要、`why` 和 `cuts`。指定一至两个递增的完整工具边界，最后一个切点后仍有工作。执行 `evaluation/run.sh rollout "$B" decide < "$B/decision.json"`。执行器按指定前缀重建真实状态，再从保存点启动四条独立后继。不能用异源后缀补齐。

## 冻结与追溯

在线结束后移除凭据，在无模型环境中核对父退出、真实读写、交付、账本和失败分母。先核验完整登记，再将可执行图转入独立回放目录。

~~~bash
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
evaluation/run.sh freeze "$B/upstream/sample" "$B/frozen"
evaluation/run.sh rollout "$B" audit "$B/rechecked"
sudo -n cmp "$B/audit/manifest.csv" "$B/rechecked/manifest.csv"
~~~

[设计记录](common/sampling/design.py)保存在私有来源。现有 BPO 对照仅覆盖该策略。另行登记三图时，遵循原计划的 BPO → PaTR → TVCache 顺序，逐代确定 PaTR 比较边界与父代，再按[共享与分叉规则](TVCACHE.md)选择 TVCache 的来源与切点。
