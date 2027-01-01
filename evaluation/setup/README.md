# 评测环境与安装

[六题 BPO](../test1-e2e/bpo/README.md) · [回放指引](../workloads/REPLAY.md) · [集成环境](../../IDAX_sandbox/docs/runbook.md)

## IDAX 默认配置

| 系统 | `IDAX_sandbox/build/` 下的安装 | 构建 | 宿主整组上限 |
| --- | --- | --- | ---: |
| AgentENV | `fair/upstream` | `002da420` | 32 GiB |
| TrEnv-X 同栈代理、IDAX | `standard-kvm-batched-report/integrated` | `946901b4` | 各 12 GiB |

每台 VM 1 vCPU、4096 MiB。S 和 I 共用只读后备，I 使用 indexed 交接、Linux 自动预读和宿主原生回收。客机保留 DAMON。磁盘正文走 Direct I/O，RAM 层使用 buffered，开启 guest expedited，保存时不主动清缓存。

## 已有构建时

1. 按[集成手册](../../IDAX_sandbox/docs/runbook.md)检查 KVM、ublk、cgroup v2、免交互 sudo 和本地镜像仓库。[输入清单](../workloads/inputs.py)指定每题镜像。
2. 在新建的仓外目录中按[执行步骤](../workloads/REPLAY.md#执行)导出冻结包。`evaluation/run.sh e2e "$base" asi-prepare "$task"` [制备](experiment/prepare.py)两种安装和各自后备。
3. [准入](experiment/readiness.py)绑定 NUMA 0、CPU 8 到 54 的偶数核，核对冷态、20 个平稳间隔和预算。三系统依次运行，完成后释放本次资源。

## 缺失安装时

已测版本把构建输入的相对路径和内容写入安装清单。复建使用记录该构建的独立工作树，按同版手册准备 vendor 源码、工具盘和父安装。`work` 取仓库外未用的绝对路径。


~~~bash
git worktree add --detach "$work" 30a65353
cd "$work"
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EBu -m evaluation.setup.batched_report_build
~~~

新工作树的安装留在其自身的 `IDAX_sandbox/build/`。既有安装不要覆盖或链接替换。计时前核对实际安装与登记的构建，版本变化单独开批。

## 本目录入口

[上游构建](provision.py)和 [KVM 探测](kvm_probe.py)各自独立。`evaluation/run.sh kvm-probe stock` 适用于无来源扩展的宿主，扩展宿主用 `patched`。实际 S/I 回放均关闭来源扩展。制备与准入集中在 [experiment](experiment/)。
