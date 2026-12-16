# Agent Rollout 系统评测

[九组实测和逐次数据](../docs/evaluation/results/FAIR-RESULTS.md) · [如何采样](workloads/README.md#如何采样) · [分叉与回放](rollout/README.md#四路离线前缀共享) · [宿主监控](AgentSandboxBench/README.md)

四路搜索已完成两批独立回放。见[主实验与瓶颈分析](branching/results/b16/README.md)、[Shale 原型对照](shale/results/s16/README.md)和[复现入口](branching/RUNBOOK.md)。下文保留此前批次的复现步骤。

## 四组零驻留回放

正式批次为 `fair-1215`。四组统一开启 DAMON、页报告和根盘正文 Direct I/O，S、C 共用封层恢复路径。[公平性协议](ablation/FAIR.md)说明版本和对照，[验收说明](ablation/README.md)列出逐次核查和输出字段。复用已冻结的九张图，无需重新采样或调用模型。构建、预制镜像、离线输入和原始回执留在 `cpu-15`。

只复查结果时，在仓库根运行 `evaluation/run.sh ablation report --check-docs`。脚本从本机回执重算六份发布文件并核对两处首页摘要。未指定 `DAG_OUT` 和 `DAG_BATCH` 时，`evaluation/run.sh report` 也默认导出本批次。

### 复现实测

宿主、集成构建与本地镜像按[准备步骤](#1-准备任务和宿主)配置。以下命令使用实验机已有的冻结图、目标文件和原有 `IDAX_sandbox/build/integrated/`。两侧构建单独放在 `IDAX_sandbox/build/fair/`。上游的锁定 OCI 工具层在准备阶段转为只读 ext4，并核对文件内容、权限、链接和版本。

~~~bash
source IDAX_sandbox/scripts/env.sh
python3 -m evaluation.ablation.setup.provision
python3 -m evaluation.ablation.setup.build_integrated

run=evaluation/run.sh
export DAG_TARGET=evaluation/.artifacts/systems-20261214/target.json
"$run" ablation prepare
"$run" ablation prepare --check
batch="repeat-$(date +%Y%m%d-%H%M%S)"
"$run" ablation run --batch "$batch" &&
    "$run" ablation report --batch "$batch"
~~~

`prepare` 创建或复用三项任务共九份预制镜像。`run` 先核对两套构建、12 个镜像引用、独立基底内容、四组启动参数和冻结图，再按 [plan.csv](ablation/plan.csv) 串行执行，第二轮反序。运行前所有检查和正式回放中的检查均已内置，无需额外的功能批次。若只想预检，可使用 `"$run" ablation check --batch "check-$batch"`，它会单独保存预检清单。

断点后用 `"$run" ablation run --batch "$batch" --resume`。若有失败尝试，先查验原因及清理回执，再追加 `--retry-reason "实际原因"`。续跑核对原批次的输入、已通过回执与执行顺序，保留所有尝试。任务得分为零也计入分母。完整批次通过审计后，报告写入 `evaluation/.artifacts/ablation/<批次>/`。

## 采样和自然缓存双组流程

以下保留新轨迹采样和历史 A/C 实验的命令。新采样不会进入冻结的四组回放。

在上游 AgentENV 上用真实模型和工具生成轨迹，冻结后在同一宿主依次运行 AgentENV 和 IDAX。每个任务采集两组，每组 4 路。GRPO 与离线 TVCache 复用一组，BPO 另采一组。正式回放不请求模型，不注入模型等待，也不重放采样时的排队。每次 checkpoint 成功后，依赖该快照的下一阶段停留 100 ms 再继续。工具脚本内的等待保留。

## 一次实验怎么运行

[run.sh](run.sh) 是三任务的统一入口。下文从仓库根目录用 Bash 执行。只有 `sample` 会访问模型并产生费用。已有本机镜像和 target 时，从第 2 步开始。复查自然缓存批次见[原批次命令](../docs/evaluation/archive/2026-12-14/RESULTS.md#复查和复现)。

刚检出代码时可用 `DAG_PROVIDER=epcc evaluation/run.sh plan xarray grpo` 查看模型、策略与缺少的输入。缺少默认 target 时，规划使用配置默认值。显式指定的 `DAG_TARGET` 必须存在。正式运行前仍需检查宿主和镜像。

| 简称 | 任务 | 每台 VM | 终验 |
| --- | --- | --- | --- |
| xarray | [pydata__xarray-6992](workloads/tasks/pydata__xarray-6992/manifest.json) | 2 vCPU、2 GiB | 上游 12 项 FAIL_TO_PASS 全通过 |
| hf | [hf-model-inference](workloads/tasks/hf-model-inference/manifest.json) | 2 vCPU、8 GiB | 锁定的 Terminal-Bench 四组服务检查 |
| c4 | [reshard-c4-data](workloads/tasks/reshard-c4-data/manifest.json) | 2 vCPU、8 GiB | 离线样本 9,898 个文件，还原哈希与分片约束 |

### 1. 准备任务和宿主

依照[构建手册](../IDAX_sandbox/docs/runbook.md)准备支持 KVM 来源映射的 Linux 宿主、两套构建和本机 registry。使用已装好[依赖](workloads/requirements.txt)的 Python。脚本的 VM 操作使用 `sudo -n /usr/bin/python3`，也要在该解释器中安装运行依赖。两个后端用同一份锁定 OCI 来源和输入，镜像转换在测量前完成。

~~~bash
bash IDAX_sandbox/scripts/prepare-registry.sh
export REGCTL_CONFIG="$PWD/IDAX_sandbox/runtime/regctl.json"
tools=evaluation/workloads/tools
regctl=IDAX_sandbox/build/upstream/assets/regctl/v0.11.5/regctl
source_image=$(python3 -c 'import json; print(json.load(open("evaluation/workloads/tasks/pydata__xarray-6992/manifest.json"))["image"]["reference"])')
"$regctl" image copy "$source_image" localhost:15000/pilot/pydata-xarray-6992:base
python3 "$tools/prepare_hf_c4_images.py" --fetch
python3 "$tools/task_inputs.py" --task pydata__xarray-6992
python3 "$tools/task_inputs.py" --task hf-model-inference --fetch
python3 "$tools/task_inputs.py" --task reshard-c4-data
~~~

在工作盘创建专用目录，将下面的 `DAG_STORAGE` 设置为其绝对路径。运行目录与缓存必须在同一挂载点，降权后服务用户应能穿过父目录。空间要求见[运行与复查](rollout/README.md#运行与复查)。以下命令以独占方式新建 target，已有配置可直接跳过。target 仅存路径、镜像映射和运行设置。

~~~bash
export DAG_STORAGE=/data/idax-rollout
mkdir -p evaluation/.artifacts/epcc "$DAG_STORAGE"
python3 - <<'PY'
from pathlib import Path
import json, os
task = "pydata__xarray-6992"
image = json.loads(Path("evaluation/workloads/tasks", task, "manifest.json").read_text())["image"]
disk = Path(os.environ["DAG_STORAGE"]).resolve()
target = dict(regctl_config=os.environ["REGCTL_CONFIG"],
              runtime_root=str(disk / "runtime"), image_cache_root=str(disk / "prepared-caches"),
              require_prepared=True, drop_host_caches=False,
              images={task: dict(source_digest=image["digest"],
                                 reference="localhost:15000/pilot/pydata-xarray-6992@" + image["digest"])})
with open("evaluation/.artifacts/epcc/target.json", "x") as f:
    json.dump(target, f, indent=2)
PY
~~~

### 2. 预制镜像并检查计划

`prepare` 根据构建、任务和配置复用或生成 6 份镜像。只核验现有缓存可跳过 `prepare` 直接运行 `check`。构建清单或镜像摘要变化时，重新准备后再运行。保留自然宿主缓存。

~~~bash
run=evaluation/run.sh
export DAG_PROVIDER=epcc DAG_TARGET=evaluation/.artifacts/epcc/target.json
export DAG_BATCH="epcc-$(date +%Y%m%d-%H%M%S)"
export DAG_OUT="evaluation/.artifacts/$DAG_BATCH"
export DAG_ROUNDS=2
"$run" prepare
"$run" check
"$run" plan xarray grpo
~~~

### 3. 先验收 Xarray

确认计划中的供应商、模型和推理档位。按照[如何采样](workloads/README.md#如何采样)在宿主导出 `EPCC_API_KEY`。第一路自由求解，后续路径只参考历史命令。四路各从冷启动、新对话开始，按实际结果离线判断可共享前缀。

~~~bash
"$run" sample xarray grpo
"$run" inspect xarray grpo
~~~

检查 4 条路径的 `terminal_reason`、`verifier.exit_code`、`verifier.pytest`、参考来源和回收状态。每条 Xarray 路径都应单独报告 12 项结果。自然停止但未通过终验的路径保留并计入分母。未封存的组通过[中断报告](rollout/README.md#核对真实采样和回放)排查。需要更改环境或指引时保留原组，换批次名整组重采。

### 4. 冻结其余五组并编译三张共享图

~~~bash
for task in xarray hf c4; do
    if [[ $task != xarray ]]; then
        "$run" sample "$task" grpo || break
        "$run" inspect "$task" grpo || break
    fi
    "$run" compile "$task" tvcache || break
    "$run" sample "$task" bpo || break
    "$run" inspect "$task" bpo || break
done
~~~

`compile` 复用 GRPO 原始记录，输出来源哈希、逐路实际匹配深度、分叉位置与节省的工具次数。BPO 固定在主干第 2 轮结束时保存快照及对话，主干终验并回收后再恢复三路。该实验不估计决策熵，不训练策略。

### 5. 两轮交叉配对并审计

每个场景在 AgentENV 和 IDAX 各跑两次。顺序为 A、C、C、A 或 C、A、A、C，A 表示 AgentENV，C 表示 IDAX。两套系统在同一台宿主上依次运行。组内并发由冻结图决定。一次快速验收可设 `DAG_ROUNDS=1`，会失去反序对照。

~~~bash
for task in xarray hf c4; do
    for strategy in grpo bpo tvcache; do
        "$run" replay "$task" "$strategy" || break 2
    done
done
"$run" report
~~~

| 保留内容 | 位置 |
| --- | --- |
| 私有采样、模型回执及冻结事件 | `evaluation/.artifacts/sampling/<任务 ID>/<简称>-<批次>-{g1,b1}/` |
| TVCache 派生图 | `$DAG_OUT/oracle/<简称>/`，可用 `DAG_ORACLE` 指定已有目录 |
| 逐次原始测量、回收和监控 | `$DAG_OUT/<简称>-<策略>/matrix.json` 与同目录下的 `attempt-*` |
| 审计后的汇总和逐次表 | `$DAG_OUT/summary.json`、`$DAG_OUT/metrics.csv` |

[审计程序](rollout/dag_report.py)核对九组完整性、A/C 顺序、预制镜像、冻结哈希、逐事件依赖、共享边反馈、零等待、分支终验及资源回收。私有路径的文本变化单列。复跑已有图时沿用原 `DAG_BATCH` 和 `DAG_ORACLE`，换一个空的 `DAG_OUT`。Git 中只发布经过检查的汇总与文档。
