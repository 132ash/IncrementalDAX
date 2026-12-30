# 评测构建与已验证安装

## test1-e2e 的构建和制备

[主实验](../test1-e2e/README.md)使用两种安装。上游 A 采样和受控前缀验证使用 `IDAX_sandbox/build/fair/upstream`，新批次用 `init "$B/upstream" --guest 1x4096`，每台 1 vCPU、4 GiB。三组系统使用同一个 `IDAX_sandbox/build/standard-kvm-clear/integrated`，每台 1 vCPU、4 GiB。Maven 实例的系统 build_id 为 `0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548`。

1. 先按[集成手册](../../IDAX_sandbox/docs/runbook.md)检查主机、vendor、编译器、工具盘和 KVM。A 的构建器为 [provision.py](provision.py)。镜像由本地仓库按[固定输入](../workloads/inputs.py)提供。
2. 系统端从[已有 stream](#交接页重读与大读预填)派生[清除版](#每次保存清除-guest-普通文件缓存)。缺少依赖时按下文逐层制备。安装存在时先读回清单和输入摘要。当前 clear 链引用本目录 30 个输入和 checkpoint/probes 下 4 个文件，路径也参与构建身份。
3. 从冻结包制备时调用 `evaluation/run.sh e2e "$D" prepare maven`。[入口](../test1-e2e/run.sh)先验证范围，再复制 manifest，初始化 `--guest 1x4096 --standard-clear buffered --guest-expedited`。[prepare](experiment/prepare.py)只复用核验过的镜像后备，保持服务和可写目录独立。
4. [readiness](experiment/readiness.py)负责固定 NUMA 0 和 CPU 8 至 54 的偶数核、检查冷态和连续平稳区间。[系统执行器](../workloads/common/replay/suite.py)验证共享后备并分离诊断和计时。只有 D 使用 `--clear-cache`，S 与 I 保持关闭。

下面保留[历史五系统设计](../docs/README.md)和早期诊断的安装与复核方式。旧构建可按原开关显式选择，旧图和旧开关见[归档索引](../archive/README.md)。

## 已有构建时

按[历史复测命令](../docs/README.md#复现当前可运行的对照)生成独立目标。复现早期检查点诊断时，可在仓库根用下例核对该诊断的两份安装、锁定脚本和图。`batch` 为早期诊断批次绝对路径。下例只读配置，不会写入锁或运行 VM。

~~~bash
/usr/bin/python3 -B - "$batch" <<'PY'
from pathlib import Path
import sys
from evaluation.checkpoint.suite import lockfile
info = lockfile(Path(sys.argv[1]), "TB")
print(info["upstream"], info["build_id"], info["graphs"])
PY
~~~

镜像准备需要运行中的本地 registry、regctl 配置、KVM、ublk、cgroup v2、免交互 sudo 和足够的本地磁盘。工作卷中 `runtime` 与 `prepared-caches` 须支持硬链接。成本试验每个切点前需留足 20 GiB 安全余量。建图与回放前核对内存上限。避免全局清缓存。

诊断模块是可重建中间产物。清理后仅在需要诊断时构建，与当前实验内核匹配。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -Bu -m evaluation.setup.next_build kernel probes
~~~

对[文件生命周期诊断](../archive/COMMANDS.md#文件生命周期)，已有配套的 `kernel` 和 `Module.symvers` 时按需单独构建。Django 复用 `ownership`，Ruff 使用独立的 `lifecycle` 模块，容纳全量主动交接在冻结与恢复之间的逐页事件。构建输出分别位于 `opt19-next/probe/ownership.ko` 和 `opt19-next/lifecycle/lifecycle.ko`。若已有匹配模块，只构建缺少的一项。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -Bu -m evaluation.setup.next_build ownership lifecycle
~~~

[合成普通文件诊断](../checkpoint/files/README.md)在同一内核准备完成后用 `evaluation/run.sh file-build "$batch"` 生成 `opt19-next/file_rq/file_rq.ko` 和批次内的静态 `fixture`。模块显式启用 `IDAX_FILE_RQ`，只增加诊断记录。需要 GCC、静态 libcrypto 与匹配的 `Module.symvers`。常规后端和已有探针构建保持原配置。

整图 [`--trace-writers`](../archive/COMMANDS.md#分叉后的内容重叠) 使用同一内核构建目录和独立的 `opt19-next/writers/writers.ko`。仅为写入诊断构建，不覆盖前两种模块。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -Bu -m evaluation.setup.next_build writers
~~~

观测[未保存的同父分支](../archive/COMMANDS.md#未保存的同父分支)时，在同一环境中单独构建 `opt19-next/branches/branches.ko`。该模块使用配套内核的 SHA-256 接口。与 `writers.ko` 的事件格式不同，同一次回放只选择其中一个。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -Bu -m evaluation.setup.next_build branches
~~~

## 缺失安装时

这些适配脚本按依赖顺序生成不同的构建制品。它们共用一套评测入口。只执行缺失步骤，不能覆盖已签收安装。独立构建使用锁定的 vendor 源树、离线 Cargo、musl 及已准备的工具盘。

| 产物 | 构建模块及参数 |
| --- | --- |
| 上游与公平 I/O 适配 | `evaluation.setup.provision`、`evaluation.archive.setup.build_integrated` |
| 交接计数、显式 ZERO 与可配置 broker | `evaluation.archive.setup.build_integrated --hf-next`、`evaluation.setup.build_hf_zero --batch hf-zero-pte`、`evaluation.setup.build_performance` |
| 服务、工具盘、登记和映射复用 | `evaluation.setup.build_service`、`evaluation.setup.build kernel install` |
| 定向回收实验内核、VMM、诊断探针和安装 | `evaluation.setup.next_build` |

使用 `/usr/bin/python3 -Bu -m 模块名` 运行。构建和计量的输入发生变化时开新批次，禁止续写旧锁。

## VMM 与历史构建

[实验构建](next_build.py)在临时目录校验锁定的 Firecracker，重新生成集成钩子，再以 `--fuzz=0` 应用[定向丢弃补丁](next_memory.patch)。这样可以同时处理 private file 的匿名替换和 T 确认的旧页。单独检查可用以下命令。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -Bu -m evaluation.setup.next_build check_vmm
~~~

[构建锁](../checkpoint/suite.py)只对已验收的 `6be21be02761…` 接受历史路径。`build.py` 和 `next_discard.rs` 取当前同名文件，旧 `next_build.py`、`next_memory.patch` 按 Git 对象 ID 取提交 `4285065a` 中的精确原文。四份内容均须匹配安装清单的 SHA-256。校验这个历史版本需要包含原文件的 Git 历史。可用 `git show 4285065a:evaluation/setup/next_memory.patch` 查阅原补丁。新构建全部核对当前文件，另记录生成器、钩子和基础补丁的摘要。

已在隔离副本验证补丁和定向单测。尚未从空目录重建完整安装，未用新 VMM 重测应用成本。现有[实测结果](../../improvements/standard-kvm/results/EVIDENCE.md#保存与交接)仍对应旧安装。

## 宿主 KVM 接口实验

[宿主能力探测](kvm_probe.py)可通过 `evaluation/run.sh kvm-probe stock` 核对标准宿主，定制宿主用 `patched`。调用者需有 `/dev/kvm` 访问权。探测会创建一个短暂的空 VM，检查私有调用的返回值、标准预填和只读映射能力，随后关闭句柄。输出含本机标识，只保存在私有批次。正式计时和[调用追踪](../checkpoint/probes/kvm_trace.py)分开进行。

已有 `opt19-next/integrated` 时，[host_build](host_build.py)从临时源码树构建同一版实验 Firecracker。验证 7 项 VMM 测试，确认其余制品的摘要不变。只在缺少 `IDAX_sandbox/build/unpatched-host/integrated` 时运行。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EBu -m evaluation.setup.host_build
~~~

`evaluation/run.sh init BATCH --host-source on` 要求私有来源接口，`off` 从首次初始化起跳过它的全部调用，含探测。两组都需要标准只读槽与预填能力。准备缓存分开。普通 init 仍选择原构建。原版 L1 的源码、配置、启动和结果见[独立复核](../../improvements/standard-kvm/results/EVIDENCE.md#宿主接口)。

[裸机 K 基线](../../improvements/standard-kvm/results/BASELINE.md)使用该独立构建。原宿主 B 须先核对启动身份、[冻结制品和图](../../improvements/standard-kvm/results/BASELINE.md#基线复算)，再用同一构建显式 off。Xarray 与 Ruff 比较均使用 `--wait zero --cap 30.5`。

### 标准 KVM 候选

仅通过 `evaluation/run.sh init BATCH` 的显式选项选择候选，后端固定为 C。每种配置使用独立的新批次和准备缓存。所有候选从准备开始都设 `host_source=off`，保留只读槽、标准预填、`demand_batch=Y` 和每次恢复 131,072 B 预算。普通 `init` 的默认构建不变。

| init 选项 | `IDAX_sandbox/build/` 下的安装 | 用途 |
| --- | --- | --- |
| `--standard-kvm hints` | `standard-kvm-vmm/integrated` | 仅供复核早期筛选，沿用 B guest。旧提示尚未收紧完整页和私有页边界，不建议部署 |
| `--standard-kvm off` | `standard-kvm/integrated` | 在完整候选中关闭新增预填，用于核对回退行为 |
| `--standard-kvm read`、`mmap` 或 `both` | `standard-kvm/integrated` | 在完整 guest 上分别启用顺序小读、映射预测或两者，使用原恢复顺序 |
| `--standard-restore read`、`mmap` 或 `both` | `standard-kvm-restore/integrated` | 复用完整 guest，在相同恢复预算内合并提示并优先选择长连续段 |
| `--standard-cold file` 或 `near` | `standard-kvm-cold/integrated` | 只在冷映射筛选使用。在 O 的基础上把新映射请求改为有限文件预读，near 另同步预填前 16 页以内 |
| `--standard-fast MODE` | `standard-kvm-fast/integrated` | 在恢复版上分别验证[单页读取、短提示和恢复排序](#标准-kvm-读与恢复优化) |
| `--host-source off` | `unpatched-host/integrated` | 回退到 B 的原 VMM 和 guest，继续禁用宿主私有接口 |

**只构建缺少的阶段。** [构建器](standard_build.py)要求 K/B 锁定的 `unpatched-host` 安装、对应的 `opt19-next` 源树与内核配置。若首次构建 VMM 或复核 K/B 文件诊断时缺少配套模块，从[基线私有归档](../../improvements/standard-kvm/results/BASELINE.md#基线复算)的 `lock/file_rq.ko` 恢复到 `IDAX_sandbox/build/opt19-next/file_rq/file_rq.ko`。核对 SHA-256 为 `14690c3afd86c73e73c6d0da3eb9229987dc285563ec0d6b3bec0798d3013876`。已有文件不匹配时保留现场，另用独立目录恢复。K/B 复核使用同一归档的 `lock/fixture`，避免调用通用 `file-build` 重建锁定模块。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EBu -m evaluation.setup.standard_build vmm
/usr/bin/python3 -EBu -m evaluation.setup.standard_build guest
/usr/bin/python3 -EBu -m evaluation.setup.restore_build
~~~

第一步生成独立 VMM。第二步复用该二进制，在临时树应用 [guest 补丁](../../idaxfs/linux/idax/standard-kvm/guest.patch)，编译内核及匹配的 `file_rq.ko`。第三步生成[恢复版](restore_build.py)，沿用第二步内核和模块，只更换 VMM。三套安装均拒绝覆盖。候选批次的 `file-build` 校验本安装内的模块并生成批次夹具。正式计时不加载诊断模块。

另做冷映射筛选时，第三步完成后在相同环境运行 `/usr/bin/python3 -EBu -m evaluation.setup.cold_build`。[构建器](cold_build.py)核对完整恢复安装及依赖，应用[单独补丁](../../IDAX_sandbox/src/firecracker-standard/cold.patch)。保留原 seccomp 过滤器。两种模式都读回 guest 值 3，额外记录 `restore_build_id`、`file_advice=madvise` 和文件建议计数。

核对安装清单的 `parent_build_id`、`standard_kvm.build` 与 `file_rq_sha256`。恢复顺序试验还记录 `standard_build_id`。逐 VMM 的 `host-source.jsonl` 应显示 `source_hints=false`、各类私有调用均为 0、`standard_prefault` 与选择一致，恢复顺序试验另有 `restore_order=longest`。完整 guest 的 `native_cache.standard_prefault` 对应 off、read、mmap、both 分别为 0、1、2、3。详见[策略核验](../workloads/runner/vm/host_source.py)与[来宾读回](../workloads/runner/vm/damon.py)。

### 标准 KVM 读与恢复优化

前三步齐备后，在仓库根执行以下命令，无需构建冷映射版。[构建器](fast_build.py)核对已有安装，在临时树应用 [guest](../../idaxfs/linux/idax/standard-kvm/fast.patch) 和 [VMM](../../IDAX_sandbox/src/firecracker-standard/fast.patch) 补丁，运行 VMM 定向测试，重编匹配的 `file_rq.ko`。相对恢复版，制品清单中只替换内核和 Firecracker，另记 `restore_build_id` 和 `fast_path=true`，拒绝覆盖已有安装。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EBu -m evaluation.setup.fast_build
~~~

`evaluation/run.sh init BATCH --standard-fast MODE` 只选下表一个模式。各模式沿用 `--standard-restore both` 的 `native_cache.standard_prefault=3`、`restore_order=longest` 和 128 KiB 恢复预算。

| guest 行为 | `native_cache.standard_read_opt` 读回 | 原排序 | 允许跳过重复排序 |
| --- | ---: | --- | --- |
| 沿用原读取路径 | 0 | 用原构建 `--standard-restore both` 对照 | `restore` |
| 对齐整页读复核已有映射，减少重复解析 | 1 | `lookup` | `fastlookup` |
| 跳过仅覆盖 2–3 页的顺序读提示，保留 mmap 提示 | 2 | `stream` | `faststream` |
| 同时启用两项读取优化 | 3 | 无单独模式 | `full` |

`restore` 不追加读取参数，guest 默认读回 0。原恢复版没有该参数。VMM 仅在提示已按来源、代次和偏移排好并合并、首个最长段足以用完预算时跳过排序，仍检查全部提示。其余输入走原合并排序流程。用 `host-source.jsonl` 的 `fast_order` 核对策略，用 `fast_order_used` 核对本次恢复是否实际跳过排序。

## 版本回收实验

[独立构建](version_build.py)从上述已验收的 `6be21be02761…`、配套内核构建目录和集成存储适配输入起步。在工作树根目录执行，已有 `version-reclamation/integrated` 时跳过重建。短片段缺少模块可单独运行 `version_build probes`，正式组不需要模块。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.discard_vmm
/usr/bin/python3 -EB -m evaluation.setup.version_build probes native install
~~~

[设备构建](discard_vmm.py)重放锁定补丁并运行块设备与 RAM 测试。存储在临时副本里应用生成器、执行测试和编译。安装前核对两份源码清单，拒绝覆盖既有安装。复用原服务、broker、guest 内核与工具盘内容，仅替换 Firecracker、idax-native 和工具盘内按设备能力选择挂载选项的 `/init`，检查工具盘与新产物摘要。原 vendor 和两套既有安装保留。实验安装与可重建模块分别在 `IDAX_sandbox/build/version-reclamation/{integrated,probes}`。操作见[版本回收](../archive/COMMANDS.md#版本回收)。

## 同机读写与保存恢复

以下为显式筛选安装，依赖上文 fast 版。每个安装独立，已存在时只验清单，不重新写入。先执行 `source IDAX_sandbox/scripts/env.sh`，按依赖构建缺少的项。

| 构建命令（在仓库根执行） | `evaluation/run.sh init BATCH` 的参数 | 相对直接父版的变化 |
| --- | --- | --- |
| `/usr/bin/python3 -EB -m evaluation.setup.sequential_build` | `--standard-sequential` | fastlookup 只对已建立的连续窗口简化单页解析，guest 和诊断模块一起编译 |
| `/usr/bin/python3 -EB -m evaluation.setup.sparse_build sparse` | `--standard-sparse [buffered]` | 基于 sequential，只为可能丢弃的区段读取宿主页表 |
| `/usr/bin/python3 -EB -m evaluation.setup.sparse_build ahead` | `--standard-ahead [buffered]` | 基于 sparse，仅对预填中已经接纳的 4–512 页读和映射区段建议文件预读 |
| `/usr/bin/python3 -EB -m evaluation.setup.report_build` | `--standard-report [buffered]` | 基于 sparse，guest 按节点、zone 和 order 核对已报告的空闲块数 |
| `/usr/bin/python3 -EB -m evaluation.setup.combined_build` | `--standard-combined [buffered]` | 基于 report 和 ahead，增量保存按 64 页排除两份日志均干净且无丢弃候选的范围 |
| `/usr/bin/python3 -EB -m evaluation.setup.local_build` | `--standard-local [buffered]` | 只替换 combined 的 aenv，缩短 HTTP 回环调用初始化 |
| `/usr/bin/python3 -EB -m evaluation.setup.keyboard_build` | `--standard-keyboard [buffered]` | 只替换 combined 的 VMM，补齐 IDAX 冷启动的键盘识别应答 |
| `/usr/bin/python3 -EB -m evaluation.setup.publish_build` | `--standard-publish [buffered]` | 只替换 combined 的 server，写入与回读 RAM 临时文件重叠 |
| `/usr/bin/python3 -EB -m evaluation.setup.tuned_build` | `--standard-tuned [buffered]` | 组合 local、keyboard、publish，复用 combined 的 guest 及其模块 |
| `/usr/bin/python3 -EB -m evaluation.setup.window_build` | `--standard-window [buffered]` | 基于 combined 的顺序来源复用实验，替换 guest，重建配套模块 |
| `/usr/bin/python3 -EB -m evaluation.setup.base_build` | `--standard-base [buffered]` | 基于 keyboard 的只读根盘基底按需预读实验，整轮读量增加 |

每个构建放在 `IDAX_sandbox/build/standard-kvm-名称/integrated`。方括号表示可选，省略走 RAM 层直接 I/O。显式 `buffered` 只改变当前服务的 RAM 快照下层读法，保留根盘直接 I/O、同机恢复承诺、128 KiB 恢复预填和私有接口关闭。普通批次、旧构建和上游 A 不接受这个开关。小样数据和适用范围见[本批验收](../../improvements/standard-kvm/results/ACCEPTANCE.md#agentenv-同机小样)。

[等待优化小样](../../improvements/standard-kvm/results/ACCEPTANCE.md#本地命令与保存等待)只测新版本的 buffered 组合。在这批候选中仅 publish 和 tuned 给服务设置 `IDAX_RAM_STREAM_HASH=on`，按实际运行的 server 路径及环境复核。window 和 base 各自筛选，未组合。所有新安装均须显式选择。回退使用新目录与 `--host-source off`。

### 冷启动和写入布局

从已核验的 tuned 开始，在仓库根加载 `source IDAX_sandbox/scripts/env.sh`，按依赖顺序在空的候选构建目录安装。脚本拒绝覆盖已有安装。候选均使用 `IDAX_sandbox/build/standard-kvm-名称/integrated`。原版函数图观察仍用原 guest。

```bash
for step in lean_build quick_build swift_build slim_build; do
    /usr/bin/python3 -EB -m "evaluation.setup.$step" || break
done
```

到这里已具备 handoff 所需的 slim。当前 wake 无需构建下列历史分支。仅为复核旧对照，holes 依次用 `holes_build`、`holes_server`、`holes_install`，placement 依次用 `placement_native`、`placement_build`，调用方式与上方相同。

- `--standard-lean` 和 `--standard-quick` 分别替换 guest 和服务端，`--standard-swift` 组合两者。slim 在 swift 上换用延迟初始化的 guest。holes 在 swift 上替换 VMM 和服务端，仅处理顶层显式 ZERO。placement 在 slim 上只替换写入服务。均用 `evaluation/run.sh init "$batch" --standard-slim buffered` 的形式显式选择，省略 buffered 时沿用原直接 I/O。成本结果仅覆盖 buffered。
- 机制验证、真实后备和开关读取见[冷启动和写路径验收](../../improvements/standard-kvm/results/ACCEPTANCE.md#冷启动与写入布局)。原有 C 和标准宿主回退路径保持原样。

### 父机首次交接

先按[上一节](#冷启动和写入布局)构建 slim。加载 `source IDAX_sandbox/scripts/env.sh` 后在仓库根执行 `/usr/bin/python3 -EB -m evaluation.setup.handoff_build`，安装 `standard-kvm-handoff/integrated`。选择 `evaluation/run.sh init "$batch" --standard-handoff buffered`。该构建仅更换 VMM，沿用现有只读基底，在冷父首次批量交接时最多对 64 个连续范围、合计 4 MiB 给出文件读取建议，恢复预算不变。

仅在复查读取布局时，额外使用已经安装的 placement，执行 `/usr/bin/python3 -EB -m evaluation.setup.handoff_placement`，再以 `--standard-handoff-placement buffered` 选择 `standard-kvm-handoff-placement/integrated`。对应对照为 `--standard-placement buffered`。两条路径均为显式实验。测量范围和回退见[验收](../../improvements/standard-kvm/results/PARENT.md)。

### 冷启动和冻结

以上一节的 handoff 为对照。加载 `source IDAX_sandbox/scripts/env.sh` 后在仓库根运行 `/usr/bin/python3 -EB -m evaluation.setup.wake_build`。独立安装到 `IDAX_sandbox/build/standard-kvm-wake/integrated`，仅更换 server，安装前后核验 handoff 的制品与源码。已存在的目录不会被覆盖。

- `evaluation/run.sh init "$control" --standard-handoff buffered` 保持原来的 guest RCU 策略。
- `evaluation/run.sh init "$rcu" --standard-handoff buffered --guest-expedited` 在同一 guest 上设置 `rcupdate.rcu_expedited=1`。这个参数影响整个 guest，启动及后继核验会读取实际值和两个 normal 选项。
- `evaluation/run.sh init "$wake" --standard-wake buffered --guest-expedited` 在上述设置上加入镜像原生基底未命中时的异步层写回，以及 broker 元数据读写缓冲。不带末尾开关可独立使用服务候选，未做该组合的计时。

各变量应为不同的仓外绝对路径。继续使用原有 `prepare`、`file-build` 和 `file-io`。新服务保留逐文件同步、目录同步、FLUSH 和启动前检查，未改宿主参数。[小样验收和批量复算](../../improvements/standard-kvm/results/LIFECYCLE.md)

### 索引交接 guest

[独立构建](indexed_build.py)需要上节的 wake 安装 `83b89b9a993d…` 及其配套的 `opt19-next` 源码和配置。在仓库根执行以下命令。脚本核对 wake 的制品和输入，仅允许七个交接相关的驱动文件变化。先应用集成适配，再应用标准 KVM 的 guest、fast 和 sequential 补丁。构建清单还记录原始 `mm/filemap.c` 和[页移除补丁](../../idaxfs/linux/patches/linux-indexed.patch)的摘要。首次与增量构建都在私有内核树同步 `include/linux/idax_native_cache.h`，并在普通页退出文件缓存时通知写入索引。

```bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.indexed_build
```

首次构建在 `IDAX_sandbox/build/standard-kvm-indexed/objects` 独立编译 slim 配置的内核，后续调试可复用此目录。新内核与配套 `file_rq.ko` 安装到同级 `integrated`，保留 wake 的 VMM、服务和工具盘摘要。已有安装会拒绝覆盖。

按[工作负载指引](../archive/workloads/README.md#运行方式)新建仓外批次。初始化用 `sudo -n evaluation/run.sh init "$batch" --standard-indexed buffered --guest-expedited`，制备后仅在 C 回放时追加 `--handoff indexed` 启用索引交接和定向归还。省略该参数保留同一新内核的常规 C 对照。原 wake 对照仍用单独的 `--standard-wake` 批次。

### 首读批量准备 guest

[独立构建](firstread_build.py)以已校验的 `standard-kvm-indexed` 安装 `1cfe06e93927…` 为父本。在仓库根执行以下命令，使用普通可遍历的构建目录，便于降权后的 VM 读取内核。

```bash
umask 022
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.firstread_build
```

在 `IDAX_sandbox/build/standard-kvm-firstread/objects` 独立生成 slim 内核对象，重放索引交接补丁，再应用[首读补丁](../../idaxfs/linux/idax/standard-kvm/firstread.patch)。只替换内核并重新构建配套探针。保留父本服务、VMM 和工具盘。构建校验配置、各输入与制品摘要，拒绝覆盖已有 `integrated` 安装。

复现[早期首读实验](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)时新建独立批次，选择 `--guest 1x4096 --standard-firstread buffered --guest-expedited`。同构建 S 只共享基础镜像，C 加 `--handoff indexed` 启用写索引与定向归还。用 `--standard-indexed` 新建另一批次可复测首读优化前的同一策略。两种构建均使用宿主标准预填接口，禁用私有调用。批量准备仅是访问提示，失败后按原路径取数。

### 基础镜像按需预读

[独立构建](readahead_build.py)以 firstread 为父本，只替换 Firecracker。已有 firstread 安装时在仓库根执行以下命令。

```bash
umask 022
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.readahead_build
```

使用 `--guest 1x4096 --standard-readahead buffered --guest-expedited` 初始化新批次。在原交接 VMM 上复用[基础镜像补丁](../../IDAX_sandbox/src/firecracker-standard/base.patch)。只有完整、只读的第 0 层基底映射使用 `MADV_NORMAL`，由宿主在实际缺页时决定预读。增量窗口、guest 内核、保存与持久化边界保持不变。S 和 C 均在每台 VM 读回 `base_normal=1`、`base_failed=0`。旧 `--standard-base` 属于另一套构建。

按需预读可能增加读取字节和驻留量。比较时同时报告读请求数、读取量、峰值、I/O 等待和端到端时间。见[冷启动与工具长尾](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#冷启动与工具长尾)。[EPCC 八任务](../docs/agent.md#性能回放)与[受控六任务](../docs/replay.md)的两轮对照均显式选用该构建。前者另用 A 的 2 vCPU、8 GiB 安装采样，模型请求由宿主发出。沿用同一后端的制备文件，用新批次回放，要求每次开始时后备文件驻留为零。

### 交接页重读与大读预填

[stream](stream_build.py) 在已验证的 readahead 安装上更换 guest，减少命中已安装交接页时的重复解析和预测。[demand](demand_build.py) 在 stream 上扩大普通大读的同步预填，DistilBERT 两臂均有额外成本，仅用于复现对照。已有安装时跳过相应构建。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.stream_build
/usr/bin/python3 -EB -m evaluation.setup.demand_build
~~~

两者使用独立安装和同一个可重建的对象目录，串行构建。新批次使用 `--guest 1x4096 --standard-stream buffered --guest-expedited`，或将 `--standard-stream` 换为 `--standard-demand`。保留基础镜像按需预读，S 不开启交接，C 显式加 `--handoff indexed`。回退时新建 readahead 批次。两臂各自核验 FLUSH，共用只读后备文件的操作见[四图复核](../../improvements/rollouts/runtime/stream/results/ACCEPTANCE.md#复现)。

[readaround](readaround_build.py) 是[逐组冷启动复核](../../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md)的负面对照。在 stream 安装后运行 `/usr/bin/python3 -EB -m evaluation.setup.readaround_build`，新批次将 `--standard-stream` 换为 `--standard-readaround`。只替换 VMM 的基础镜像缺页提示，要求逐 VM 读回 `base_normal=0`、`base_sequential=1`、`base_failed=0`。正式回放两臂均使用 stream 的 `base_normal=1`。

### 仅保留批读优化的 guest

[bulk 构建器](bulk_build.py)要求上面的 firstread 已安装。它叠加[回退补丁](../../idaxfs/linux/idax/standard-kvm/bulk.patch)，恢复 indexed 对 `mmap` 故障的原始窗口，保留大块 `read()` 批量准备、去重及流状态切换。构建器在 firstread 的可再生对象目录工作，两种构建须串行编译。缺少对象时会重建，已安装的 firstread 内核保持不变。

```bash
umask 022
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EB -m evaluation.setup.bulk_build
```

安装位置为 `IDAX_sandbox/build/standard-kvm-bulk/integrated`。将新批次的初始化选项改为 `--guest 1x4096 --standard-bulk buffered --guest-expedited`，回放参数沿用主实验。该组合仅在两张 C4 诊断用图上做了成本试跑。[本次验收](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md#首读对照与取舍)区分三种内核和实际覆盖范围。

### 每次保存清除 guest 普通文件缓存

[清除版构建](clear_build.py)校验以上 stream 安装与源码。三组使用同一份 `standard-kvm-clear/integrated`，相对 stream 只换 guest 内核及配套诊断模块。首次安装前执行以下两条命令，已有安装时跳过。构建器不覆盖安装，退出时删除临时对象树。

~~~bash
source IDAX_sandbox/scripts/env.sh
/usr/bin/python3 -EBu -m evaluation.setup.clear_build
~~~

用 `evaluation/run.sh init BATCH --guest 1x4096 --standard-clear buffered --guest-expedited` 新建独立批次。原 S 和 `C --handoff indexed` 保持 `native_cache.clear_cache=N`。仅 `replay BATCH GRAPH S --clear-cache` 显式启用 Y。沿用 DAMON 和原空闲页报告。清除只作用于 guest，不能与处理宿主封存文件的 `--reclaim` 混用。

[内核入口](../../idaxfs/linux/idax/standard-kvm/clear.patch)位于冻结、封层、根确认后的 `checkpoint_flush`。[扫描](../../idaxfs/linux/idax/standard-kvm/clear.inc)遍历根盘和工具盘上普通文件的真实 folio，跳过共享映射条目、影子和非磁盘文件系统。沿用内核 `mapping_evict_folio` 的引用与脏页检查，不强制解映射，不另加同步。锁定、写回中、固定、不可回收或无法为复查分配记录的页保留。按成功范围记录 inode 与偏移，原空闲页报告完成后、RAM 导出前复查其中重新驻留的普通页，随即释放临时引用。复查之后与 VMM 暂停之间仍有短窗口，逐页判断还需独立[诊断](../checkpoint/probes/clear.patch)。

[回执核验](../workloads/runner/audit.py)从 `native_cache.clear_counts` 读取本路径的清除次数及每次的尝试、清除、跳过、复查时重新驻留页数、扫描清除耗时和复查耗时。前四项按 4 KiB 页计，后两项按 ns 计，已包含在 `capture.stages.report_free_ioctl_ns` 和 SNAPSHOT 内。最多保留一条父链的 24 次清除，超出时直接报错。按实际保存节点去重，包含单路续跑的切点。任一后继的继承记录不同或缺失即拒收。

### IDAX 默认配置

新建批次 `evaluation/run.sh init BATCH` 自动选择 `standard-kvm-batched-report`（`946901b455de050e98399fcf587c08146027c2a4ce3b2cdca3e46f7345d26930`）。C 路回放使用 1 vCPU、4096 MiB，buffered RAM、guest expedited 和 indexed 交接。保留磁盘 Direct、Linux 自动预读，关闭清除和读后回收。原上游 `upstream`、其他臂、显式构建、2×768 及已有目标文件不切换。旧通用入口用 `--opt19-next`。正式三组的 `prepare` 仍锁定 clear。

从本节的共享读取安装依次构建 native-ra、light-read、free-report、[live-report](live_report_build.py) 和 [batched-report](batched_report_build.py)。每个阶段核对父构建和配置，只补缺少的阶段。最后两步在仓库根执行。

~~~bash
(
    umask 022
    source IDAX_sandbox/scripts/env.sh
    /usr/bin/python3 -EBu -m evaluation.setup.live_report_build
    /usr/bin/python3 -EBu -m evaluation.setup.batched_report_build
)
~~~

[后台小块报告](../../idaxfs/linux/idax/standard-kvm/live-report.patch)只在 indexed 且清除关闭时启动。[默认版](../../idaxfs/linux/idax/standard-kvm/batched-report.patch)保留原 2 秒通知延迟。显式固定用 `--guest 1x4096 --standard-batched-report buffered --guest-expedited`，回放用 `C --handoff indexed`。换为 `--standard-live-report` 测 0.5 秒合并。读回 `/sys/module/page_reporting/parameters/{checkpoint_small_pages,live_small_pages}` 核对两种报告，不能按分支求和。[版本数据与回退](../../improvements/dax-readahead/results/ACCEPTANCE.md#默认配置与回退)

### IDAX 共享读取实验

[构建器](shared_reads_build.py)要求已验证的 clear 安装。仅在首次构建时执行以下命令。生成独立的 `IDAX_sandbox/build/standard-kvm-shared-reads/integrated`，保留原安装。构建时允许服务读取生成的内核，私有实验目录继续独立管理。

~~~bash
(
    umask 022
    source IDAX_sandbox/scripts/env.sh
    /usr/bin/python3 -EBu -m evaluation.setup.shared_reads_build
)
~~~

`evaluation/run.sh init BATCH --guest 1x4096 --standard-shared-reads buffered --guest-expedited` 选择[共享读取补丁](../../idaxfs/linux/idax/standard-kvm/shared-reads.patch)。工程样例使用 `prepare BATCH C django`，按[双分支验收](../../improvements/shared-reads/results/ACCEPTANCE.md)检查读取、目标写和隔离。冻结图仅开放[独立 C4 BPO 复测](../test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md)的 I 组。正式三图仍要求原构建。

### IDAX 的 DAX 预读实验

[Linux 自动预读对照](native_ra_build.py)从共享读取版派生，单独恢复原 `mm/readahead.c`，保留复制路径和显式 WILLNEED 的共享保护。构建前校验共享读取版及原 Linux 文件摘要。按上一节的环境执行 `/usr/bin/python3 -EBu -m evaluation.setup.native_ra_build`，安装到 `IDAX_sandbox/build/standard-kvm-native-ra/integrated`。选择 `--standard-native-ra buffered --guest-expedited`。本构建专用于隔离自动预读影响，未加入读后回收。见[机制结果](../../improvements/dax-readahead/results/ACCEPTANCE.md#linux-自动预读对照)。

[共享尾页读取](light_read_build.py)锁定上面的 native-ra 安装。用同一构建环境执行 `/usr/bin/python3 -EBu -m evaluation.setup.light_read_build`，安装到 `IDAX_sandbox/build/standard-kvm-light-read/integrated`。通过 `--standard-light-read buffered --guest-expedited` 选择。[补丁](../../idaxfs/linux/idax/standard-kvm/light-read.patch)减少重复块查询，允许缓冲读直接复制已确认封存的文件尾部，保留原 Linux 自动预读。沿用原配置和探针，显式实验内核只用于[独立验证](../../improvements/dax-readahead/results/ACCEPTANCE.md#共享尾页与减少重复查询)。

[保存时报告空闲小块](free_report_build.py)锁定 light-read，在同一环境执行 `/usr/bin/python3 -EBu -m evaluation.setup.free_report_build`。安装在 `IDAX_sandbox/build/standard-kvm-free-report/integrated`。用 `--standard-free-report buffered --guest-expedited` 显式选择。[补丁](../../idaxfs/linux/idax/standard-kvm/free-report.patch)在清缓存关闭的既有保存报告窗口内，额外允许报告设备支持的低阶空闲块。后台门槛仍为 6。检查 `page_reporting.checkpoint_small_pages` 的分支继承值。见[样例](../../improvements/dax-readahead/results/ACCEPTANCE.md#保存时报告空闲小块)。

[独立构建器](dax_readahead_build.py)校验上一节的安装，加入[区间预读补丁](../../idaxfs/linux/idax/standard-kvm/dax-readahead.patch)，只更换内核。安装目录为 `IDAX_sandbox/build/standard-kvm-dax-readahead/integrated`。从仓库根首次构建可执行以下命令。

~~~bash
(
    umask 022
    source IDAX_sandbox/scripts/env.sh
    /usr/bin/python3 -EBu -m evaluation.setup.dax_readahead_build
)
~~~

通过 `evaluation/run.sh init BATCH --guest 1x4096 --standard-dax-readahead buffered --guest-expedited` 显式选择。两路样例使用[机制验证命令](../../improvements/dax-readahead/results/ACCEPTANCE.md)。C4 独立单组入口用 `dax-readahead-prepare c4` 选择内核，再用同一个 `shared-reads-run` 和 `shared-reads-report`。执行器根据独立批的清单核验实际安装，保留原图、单轮和冷态准入。

[大文件顺序读取后回收](../../improvements/dax-readahead/FOLLOWUP.md)使用单独的[派生构建器](dax_scan_build.py)。已安装 DAX 预读构建后，运行同样的构建命令，将模块改为 `evaluation.setup.dax_scan_build`。安装目录为 `IDAX_sandbox/build/standard-kvm-dax-scan/integrated`。单独选择 `--standard-dax-scan buffered --guest-expedited` 或独立 C4 的 `dax-scan-prepare c4`，其余执行入口一致。两套实验内核均不改变默认制备。
