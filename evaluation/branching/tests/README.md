# 四路采样和切点核验

测试与复现只覆盖 PDF.js 和 Cython。正式结果见 [b16 六图回放](../results/b16/README.md)。从仓库根目录运行离线单测。测试使用模拟后端和固定回复，不会请求模型或启动虚拟机。

```bash
evaluation/workloads/.artifacts/venv/bin/python3 -B -m pytest -p no:cacheprovider -q evaluation/branching/tests
```

[采样测试](test_sampling.py)核对两题的两轮 BPO 指引、无固定命令的冷启动与多轮搜索，以及公开检查和终验的隔离。八轮模拟中，每轮四个候选，前七轮每路逐项检查。可继续的路径按通过项数排序，同分取编号最小的分支。第八轮四路各自执行至终验。提前终止、主干先行与物理恢复次数由[恢复测试](test_restore.py)另行覆盖。

## 冻结图预演

[回放预演](recorded_replay.py)只读冻结图和同组采样日志，用录制反馈驱动回放引擎。它重新计算完整输出的摘要，单列截断反馈数，核验分支依赖、公开检查、选路、终验与退出顺序。截断反馈沿用冻结的流摘要，仍核对模型可见文本。评分和终验采用录制结果。预演不执行工具，不启动虚拟机，不核验真实机器配置，也不写入正式指标。

```bash
/usr/bin/python3 -B -m evaluation.branching.tests.recorded_replay \
  evaluation/branching/.artifacts/b16/sampling/mozilla__pdf.js-20957/pdf-bpo-01/frozen/campaign.json
```

预演 TVCache 时，位置参数传入离线合并后的 `campaign.json`，另用 `--source` 指定冷启动采样的 `frozen/campaign.json`。

## 离线容器实测

2026-12-16 在两个锁定镜像中运行[准备检查](probe_stages.py)，使用原始 bootstrap、[BPO 引导命令](../../workloads/profiles/v2/dag4.json)和[公开评分](../profiles/stage_checks.json)。[逐项结果](data/stage-probes.csv)包含镜像摘要和本地回执 SHA-256。容器关闭外网，不调用模型和终验器，不计入 AgentENV 采样、整图回放或三方性能配对。

| 任务 | 启动时通过 | 准备后通过 | 检查到的状态 |
| --- | ---: | ---: | --- |
| PDF.js | 0/3 | 2/3 | 离线安装后加载本地 gulp。额外执行一次公开 `gulp unittestcli` 生成测试构建，1127 项中失败 0 项、待定 56 项。视框单测通过，同字体文本仍分段。 |
| Cython | 0/5 | 3/5 | 保留 NumPy 2.3.0，三个扩展已从源码目录的 `.so` 加载。公开示例仍在 `from fractions import gcd` 失败，系统解释器离开源码目录仍无法导入该包。 |

PDF.js 的 `PUPPETEER_SKIP_DOWNLOAD=true` 只禁用安装脚本的浏览器下载。Node.js 公开测试沿用原命令。

复跑时从本地注册表载入镜像，使用新的结果目录以保留原始回执。

```bash
for task in mozilla__pdf.js-20957 build-cython-ext; do
  image=$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image"]["reference"])' "evaluation/workloads/tasks/$task/manifest.json")
  podman pull --tls-verify=false "$image"
done
/usr/bin/python3 evaluation/branching/tests/probe_stages.py --output evaluation/branching/.artifacts/stage-probes-repeat
```

## 解读 cuts.csv

两题均使用 8 GiB VM。[切点测试](test_cuts.py)覆盖层索引、跨区间的显式 ZERO、父机未退出以及后继直接作答等情况。每次保存只统计新提交的最上层。正文页数 `payload_pages` 包含正文恰好全零的 `zero_payload_pages`。`zero_record_pages` 独立统计显式 ZERO 记录。父层继承空洞不计入这两种零页。`ram_layer_bytes` 还包括头、索引和尾部。

时间以纳秒记录。`create_ns` 是快照创建耗时，`checkpoint_pause_ns` 是创建后的停留，`parent_exit_ns` 是退出耗时。后继相关列按 `restored_vms` 用竖线逐项对齐。同一路恢复的父 VM 排在最前。其余按物理恢复请求的开始时间排序。`restore_start_ns`、`restore_end_ns` 与 `first_tool_end_ns` 使用整图时钟。`executable_ready_ns` 为后端恢复至可执行的耗时，`vm_queue_ns` 单列。`restore_to_first_tool_ns` 从请求开始计至首个模型工具结束，包含排队。后继直接作答时，对应工具列保留空位。首工具的根盘读写反映整个命令窗口，不能据此认定某个文件被读取。

## 独立服务隔离

[隔离测试](probe_coordination.py)在一次性特权进程内启动采样使用的网络命名空间，仅开启回环接口。确认供应商请求线程仍在原命名空间，本机临时监听端口从隔离侧不可达，同时可以读取固定地址上的本地镜像仓库。[实测回执](data/coordination.json)只记录检查结果。测试不读取模型密钥。

~~~bash
sudo -n /usr/bin/python3 -B -m evaluation.branching.tests.probe_coordination
~~~

## 公开数据与归档复核

[导出核验](test_published.py)从 b16 的公开文件复算 6 组三方配对、66 次保存和 228 次物理恢复，核对反馈、选路、终验和读者证据。[归档测试](test_cache_archive.py)在隔离目录验证硬链接识别、完整性和恢复流程。归档后的报告、导出和复算命令见[操作记录](../RUNBOOK.md#4-归档与公开复算)。
