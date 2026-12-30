# Maven 分叉后文件页复算验收

2026-12-30 · [结论与解释](PAGE_CACHE.md) · [分析实现](../../scripts/page_cache.py) · [原始对照](ANALYSIS.md)

## 目的与范围

在已有三图中，核实共享发生在哪些文件版本、兄弟 VM 和不同父快照之间，检查重读后重复页在高内存窗口的规模。验收要求能逐点核对原配对结果，保留未配对分母，按文件来源与读者数独立加总，时间序列与原成本表相符。所有数据来自已完成的 Maven 受控批。没有追加采样、模型调用、VM 回放或性能测量。

沿用 `standard-kvm-clear`、buffered、guest expedited、每 VM 1 vCPU / 4 GiB、每组 12 GiB、零模型等待。TVCache 为前缀受控图，BPO 和 PaTR 使用原始实采图。回执身份和构建由[原来的十二张表](rollout/SHA256SUMS)固定。本次新增分析、独立脚本、测试与四份聚合表，主实验和阶段索引补充入口。未改变采样、回放、内核与系统开关。

## 复算结果

- 九组诊断重新执行原页框核验。按图、配对范围和进度核对 `df/sharing.csv` 的 212 行整图记录，包括全部页及已确认清除重建且 I 同帧映射的子集。32 个 S/I、32 个 D/I、29 个三组对齐点中，分别有 23、23、19 个点能配对。其余点保留为空。
- 三组同点最大 D 冗余在 TVCache、BPO、PaTR 分别为 75.00、62.14、83.97 MiB，I 对应为零。BPO 同点 S 的 23.18 MiB 中，跨父快照为 21.89 MiB。确认清除重建的 D 冗余 39.41 MiB 中，同父为 29.62 MiB，跨父为 9.79 MiB。
- 各组独立检查保留 253 个诊断窗口，201 个同时有完整页和窗口内存读数。对 18 组无探针整图核对结果摘要、内存采样范围、整图峰值和积分，重算首次 FORK 前后及实际重叠区间。54 组独跑沿用原表，没有重新测量。四张新表从原始回执复算与首次汇总逐字节一致。
- 首轮文档链接检查时本验收文件尚未生成。补齐后复查。自动化检查覆盖公共入口 6 项、主实验和页框回归 22 项、原始十二表和新增四表摘要、布局及计划保护。默认 Python 环境缺少 pytest，测试使用系统 Python。

## 数据和字段

| 表 | 记录 | 读法 |
| --- | ---: | --- |
| [paired.csv](cache/paired.csv) | 536 | `graph / arms / point` 为配对键。`all` 保留进度、候选分母和配对页。`origin/` 与 `width/` 各自独立划分全部配对，不能跨维度相加。`cleared` 为清除后投影的并集，`cleared/` 按来源细分。`siblings/` 按清除父代分别投影。`quiet` 进一步要求 D 的选中读者全部符合原诊断的 `quiet_cleared` 规则 |
| [independent.csv](cache/independent.csv) | 28 | 每组各封存来源或全图的可测点数、出现重复的点数、最大冗余及对应页数。并列取可测页较多者。不同来源可能在不同时刻达到最大值 |
| [pressure.csv](cache/pressure.csv) | 253 | 每个诊断窗口的相对时间、同窗宿主样本数、窗口内最高 `memory.current` 和该运行的整图采样峰值。无采样或无可测页的字段留空，不插值 |
| [windows.csv](cache/windows.csv) | 54 | 无探针整图的 `before / after / overlap`。瞬时峰值为窗口内最高采样值，积分用已有的分段线性实现。重叠区间包含在 `after` 内 |

页表中 `pages` 是版本页数，`possible` 为每路都各留一份时的额外帧数。`S / D / I` 与 `extra` 为额外帧数，除以 256 得 MiB。`mapped` 是 I 全部读者都实际映射同一帧的版本页数。`within_X` 为各父快照内部冗余之和，`between` 为每个版本所涉父快照数减一再加总，`overlap_X` 为各父快照分别统计时重复计入的帧数。总冗余帧数等于 `within_X + between − overlap_X`。`inherited_S / refill_S` 只统计全部 S 读者走对应路径的额外帧，混合路径仍保留在总量中。`absent_D` 只统计直接父代记录为缺失且全部 D 读者重建的额外帧。

## 核对命令

在仓库根目录执行。公开检查无需权限和 VM。

~~~bash
evaluation/run.sh test
evaluation/run.sh e2e verify
(cd evaluation/test1-e2e/maven/batches/tdBcsxQa/cache && sha256sum -c SHA256SUMS)
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m pytest -q -p no:cacheprovider --import-mode=importlib \
    evaluation/test1-e2e/maven/tests evaluation/checkpoint/tests/test_pages.py
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
~~~

原始机从只读回执生成独立输出。脚本通过原始图清单、诊断结果和成本表摘要绑定本批，输出目录必须尚不存在。以下命令仅保留汇总并与仓内摘要核对。

~~~bash
set -euo pipefail
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
B=/data/idax-maven-three-tdBcsxQa/controlled
W=$(mktemp -d)
sudo -n /usr/bin/python3 -EB -m evaluation.test1-e2e.maven.scripts.page_cache "$B" "$W/results"
sudo -n diff -qr --exclude=SHA256SUMS evaluation/test1-e2e/maven/batches/tdBcsxQa/cache "$W/results"
sudo -n rm -- "$W/results/"{paired,independent,pressure,windows}.csv
sudo -n rmdir -- "$W/results"
rmdir -- "$W"
~~~

## 保留决定和边界

保留四张表与复算脚本。确认跨父快照共享及清缓存后的再装入，同时保留单路收益和首次保存的解释。没有同时连续的页帧与成本记录，未计算重复驻留 GiB·s 或按机制分摊整组峰值。需要因果比例时，优先验证同一 RAM 后备下的恢复路径对照。大型产物复用须另找实际有多路共读的输入。

本批没有创建 VM、快照、挂载或运行层。复算进程退出，临时页框中间数据和对照导出清理，仓外仅保留聚合图表和交付材料。原始回执及同时进行的其他工作保持原状。
