# 冷启动和发布工具的秒级长尾

2026-12-27 · [前次验收](../../firstread/results/ACCEPTANCE.md) · [运行入口](../../../evaluation/workloads/README.md#重复冷启动) · [构建](../../../evaluation/setup/README.md#基础镜像按需预读)

**部分通过。** 在本机两张图上，制备后立即回放的首张图启动耗时 2.76–3.44 秒。复用原制备镜像独立回放时，16 次启动均在 1.49 秒以内。保留独立复测入口、离线 Shell 监听和压力计数。按需预读降低了发布时延，但增加了读量和平均驻留，保留为两臂共同的显式实验。历史上的极端慢读仍可能再现。

## 目的与边界

复核[反序复测](../../firstread/results/rechecks.csv)中 SFT–TVCache、SQLite–BPO 的秒级回退。这两张图分别包含冷启动解压依赖和大量数据库冷读。另用 Retail 检查文件页等待。要求在同一图、同一 S 或 I、同等持久化与零驻留条件下分清启动和发布，验证消除重复制备对首图的影响，检查减少冷读请求的代价。保留慢样本和计时外诊断。沿用前轮启动超过 3 秒的筛查口径，不作为淘汰条件。没有预设最坏时延保证。

S 只共享基础镜像，仍保留封层和 RAM 写时复制。I 使用 C 加 `--handoff indexed`。沿用原图、镜像、命令、切点、反馈验证和释放顺序，每 VM 1 vCPU、4096 MiB，整图 12 GiB、禁 swap，CPU 8–54 中的偶数核，NUMA 0。持久刷盘、buffered RAM、加急 RCU、标准 KVM ahead、模型等待归零、100 ms 轻监控。没有额外预热、全局驱逐、同步、停顿或人为存储压力。冷态核验沿用原有的私有后备零驻留检查，guest 保留自然缓存。两臂分别使用本后端的镜像，复测只复用本臂已封存的文件。

## 长尾分解

[九次诊断](probe_runs.csv)和[诊断时间窗](probe_phases.csv)单列。诊断中逐步加入 Shell 分段、轻监控和解析计时，不能作为成本对照。六次初始设备跟踪、两次 SQLite–TVCache 解析计时和一次更新后跟踪均通过回放。整盘跟踪与本 cgroup 压力和线程阻塞栈用单调时钟对齐。

- **启动请求。** 正式回放的四批新制备样本中，先运行的一臂都比较慢，交换 S 和 I 后仍落在首图。服务启动请求的中位数是 2.366 秒，启动窗口内 cgroup I/O 等待中位数是 1.657 秒。复用镜像后分别为 0.523 和 0.177 秒。等待主要出现在启动请求阶段。证据支持同盘制备后紧接着冷读存在干扰，无法区分控制器、介质内部活动和同盘的其他 I/O。
- **发布时文件缺页。** Retail–TVCache S 的 cut1 用时 3.466 秒，诊断内 I/O 压力 1.370 秒、CPU 压力 0.026 秒，采得 45 个含 `filemap_fault` 的阻塞线程栈。整盘读请求的在途时间并集为 1.747 秒，其中单次设备服务超过 5 ms 的部分覆盖 0.793 秒。SQLite–BPO S 的 cut1 也有 0.417 秒慢读覆盖。原映射限制了基底按需预读，冷读请求多，对单次设备延迟敏感。这发生在共享基底和发布路径上，不能全算给后继的增量 DAX 首读。
- **独立的 Shell 停顿。** SQLite–BPO I 诊断中启动耗时 6.240 秒，Shell 子段占 5.429 秒，同期整个启动的 I/O 压力仅 0.260 秒，没有大于 5 ms 的设备慢读覆盖。原 HTTPServer 绑定时会调用 `getfqdn`，控制协议只需要数字端口。两次给原调用计时分别为 13.59 和 13.78 ms，未捕获超时。现用 [TCPServer 的绑定逻辑](../../../evaluation/workloads/runner/vm/guest_shell.py)避开这次名称解析，并保留动态端口、身份、随机令牌、网络隔离及就绪校验。32 次正式回放的 Shell 最长 446 ms，原来 5 秒停顿的确切根因仍未证实。

压力使用窗口内首末样本的累计 `some` 差，`sampled_s`、`probe_sampled_s` 给出实际覆盖。监控的 CPU 用量、PSI、阻塞线程数和在途时间可能重叠。空白表示未采到。整盘事件可能来自其他请求，按层叠设备只取物理盘一次。表中追踪匹配异常数按整图记录，勿跨阶段相加。Retail–BPO S 的 4096 KiB/CPU 追踪缓冲区丢事件，保留回放和压力，拒绝使用设备时间。将独立实例改为 8192 KiB/CPU 后用 Retail–TVCache S 验证，329109 条事件无覆盖丢失，仍有 10 次重复 issue、10 次未匹配完成和 6 次缺 insert。故障跟踪只作辅助。

## 对照结果与取舍

[正式逐图数据](runs.csv)和[启动与四次发布](phases.csv)覆盖 32 次回放。每种构建两批，轮换两臂次序，每批两张图，并分别在同一后备上重放一次。各批第一张均为 SQLite–BPO。两种构建都使用改后的 Shell 和监控。

| 构建和首臂 | 新制备首图启动 s | 复用首图启动 s | 启动窗口 I/O 压力 s，新制备 → 复用 |
| --- | ---: | ---: | ---: |
| firstread，I | 3.063 | 1.332 | 1.664 → 0.250 |
| firstread，S | 3.001 | 1.339 | 1.650 → 0.301 |
| readahead，I | 3.438 | 1.369 | 2.093 → 0.095 |
| readahead，S | 2.759 | 1.159 | 1.387 → 0.105 |

四批首图启动中位数 3.032 → 1.336 秒，超过 3 秒的次数 3/4 → 0/4。其余 12 次新制备图也都未超过 3 秒。所有复测的 16 次启动为 1.074–1.485 秒。复测总在制备之后，复用了同一批的后备文件，不是独立抽样。数据支持将镜像制备与多轮回放分开，不能推出所有开机或所有设备都能达到此范围。

**按需预读。** [构建器](../../../evaluation/setup/readahead_build.py)在 firstread 的交接 VMM 上复用已有的 [base 补丁](../../../IDAX_sandbox/src/firecracker-standard/base.patch)。只对绑定校验通过的完整只读基底启用 `MADV_NORMAL`，不在绑定时读文件。两臂的每台 VM 均读回一次成功、零次失败。保持其他映射策略、内核、工具盘、服务和交接开关不变。

下表在同图、同臂、同轮、同制备方式下计算 `100 × (readahead / firstread − 1)`，取 8 个配对变化的中位数。两图均为 8/8 对整图和发布变快。四次发布的压力是各工具窗口内观测值的和。整图读请求和读取量取相同存储拓扑下的 cgroup 计数，不等于物理盘事件数。

| 图 | 读请求 | 读量 | 发布 I/O 压力 | 发布耗时 | 全部工具均值 | 后继均值 | 整图 | 峰值 | 平均驻留 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite–BPO | −91.02% | +4.77% | −69.34% | −35.90% | −25.98% | +1.16% | −17.27% | +1.17% | +11.11% |
| SFT–TVCache | −73.42% | +10.06% | −84.02% | −13.52% | −8.23% | +0.78% | −5.40% | +0.42% | +4.06% |

**两臂的差距。** 以下单列复用镜像并启用按需预读的两轮。每格按 S → I 读取。采用相同 VMM 设置，避免把两臂共同的提速算作增量共享收益。

| 图和次序 | 整图 s | 全部工具均值 ms | 后继均值 ms | 峰值 GiB |
| --- | ---: | ---: | ---: | ---: |
| SQLite，I 先 | 9.55 → 9.16 | 484.31 → 473.38 | 246.11 → 238.01 | 2.01 → 1.67 |
| SQLite，S 先 | 9.31 → 8.24 | 489.52 → 417.24 | 242.36 → 231.33 | 1.97 → 1.64 |
| SFT，S 先 | 11.06 → 10.75 | 476.52 → 476.91 | 278.42 → 255.78 | 2.13 → 1.59 |
| SFT，I 先 | 10.68 → 10.49 | 468.21 → 488.96 | 272.99 → 267.03 | 2.00 → 1.59 |

建议在后续实验中将制备单列，保留紧接制备的首图并记录运行顺序，多轮比较使用独立回放目录。按需预读的代价包括更多读入和平均驻留增长，平均驻留也受整图时间缩短影响。保留原 firstread 用于历史复算和对照。若推广到其余四个任务或多图并发，先查读放大、内存积分和饱和密度。原来的 SQLite 18 秒和 SFT 6.38 秒首次发布没有再次出现，无法量化其复发概率。再次出现时按同一窗口采集设备服务、文件缺页和 Shell 子段，不删慢图。

## 复现和核验

本机 firstread 的构建 ID 为 `afd28544c60c67926a1394bb6641ad42ebafac5bba3c71482e67612f79e19ce6`，readahead 为 `e25fccb9b239d7f9118a6ef93a59035d89179a1f33f597bc4fcc1ccca3fb1645`。两套构建的制品差异限于 Firecracker。每图摘要、构建和结果摘要见 [runs.csv](runs.csv)。

在仓库根使用已安装的构建和提供冻结镜像的本地 registry。以本机的核和挂载为例。下列命令包含新制备后的首轮及复用轮，完整保留两者。`repeat` 只建立新回放批次，不承诺存储设备已经空闲。若紧接 `prepare` 调用它并立即回放，仍可能遇到首图干扰。

```bash
set -euo pipefail
run="$PWD/evaluation/run.sh"
base=$(mktemp -d /var/tmp/idax-tail-XXXXXXXX)
chmod 711 "$base"
pin=(numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
for mode in firstread readahead; do
    cp "IDAX_sandbox/build/standard-kvm-$mode/integrated/build-manifest.json" "$base/$mode.json"
done
replay_pair() {
    local dest=$1 graph=$2 order=$3 arm
    local -a opts
    for arm in "${order:0:1}" "${order:1:1}"; do
        opts=()
        if [[ $arm == C ]]; then opts=(--handoff indexed); fi
        "${pin[@]}" "$run" replay "$dest" "$graph" "$arm" --wait zero --cap 12 "${opts[@]}"
    done
}
for name in ra1 orig1 orig2 ra2 orig1-repeat ra1-repeat ra2-repeat orig2-repeat; do
    src=${name%-repeat}
    batch="$base/$name"
    if [[ $src == "$name" ]]; then
        mode=firstread
        if [[ $src == ra* ]]; then mode=readahead; fi
        sudo -n "$run" init "$batch" --guest 1x4096 --standard-"$mode" buffered --guest-expedited
        "${pin[@]}" "$run" prepare "$batch" SC sqlite tokens
    else
        sudo -n "$run" repeat "$base/$src" "$batch"
    fi
    if [[ $src == *1 ]]; then order=CS; else order=SC; fi
    replay_pair "$batch" sqlite-explore-bpo "$order"
    replay_pair "$batch" tokens-explore-tvcache "${order:1:1}${order:0:1}"
done
sudo -n /usr/bin/python3 -EB -m improvements.tail.scripts.audit "$base" "$base/tables"
```

[复算程序](../scripts/audit.py)读取批次目录和两份构建清单，验证轮次、臂序、构建、开关、制备及同臂复用的后备文件身份。调用[已有审计](../../indexed-handoff/scripts/audit.py)核对零驻留、反馈、网络隔离、资源上限、RAM 与 DAX 祖先、父退出、句柄释放、持久刷盘和清理。按阶段与计时样本对齐。无需剩余运行层。另有 `probe` 子目录时才生成诊断表。

[设备诊断](../scripts/probe.py)使用独立 tracefs 实例，限定本机 LVM 的物理读盘。准备同配置的独立 `$base/probe`，再单独运行下列命令。需要看其他阶段时替换图和臂，保留新目录。诊断采样间隔约 40 ms，仅读取本次服务的阻塞栈，扇区号不落盘。该命令复现当前诊断路径，历史 Shell 解析计时的临时探针已移除。

```bash
sudo -n "$run" init "$base/probe" --guest 1x4096 --standard-firstread buffered --guest-expedited
"${pin[@]}" "$run" prepare "$base/probe" SC retail
sudo -n "${pin[@]}" /usr/bin/python3 -EB -m improvements.tail.scripts.probe "$base/probe" retail-explore-tvcache S
```

## 验收与清理

- VMM 定向检查 35 项通过。统一入口 `evaluation/run.sh test` 40 项通过，`check` 通过。两个完整目录 `evaluation/workloads/tests` 和 `evaluation/AgentSandboxBench/tests` 共 204 项和 15 项子测试通过。32 次成本回放和 9 次诊断回放全部通过核验，未触发内存上限或登记错误。未重跑十八图、饱和部署、长程 GC 或更换宿主。
- 初始镜像制备因本地 registry 未运行而失败。保留该次清理记录，改用临时容器只读挂载已有镜像目录并核对固定摘要，结束后删除临时容器。未改变原容器的停机状态。一次诊断的设备事件缺失如上，未用于设备时间统计。
- 核对 41 个回放服务和 23 个制备服务的清理回执，确认无残留进程、cgroup、挂载、ublk、映射、临时别名或打开的后备文件。312 组硬链接均在本批释放范围内。删除本批所有运行层、制备缓存、临时构建树、临时探针及表格副本，释放约 44 GiB。保留工作区外约 62 MiB 私有审计材料和忽略目录内的显式安装。清理后复算四份 CSV，与此目录逐字节一致。既定计划摘要未变。
