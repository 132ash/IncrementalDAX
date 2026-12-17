# 评测构建与已验证安装

常规环境见[构建手册](../../IDAX_sandbox/docs/runbook.md)。当前实验机保留上游 `IDAX_sandbox/build/fair/upstream` 与实验 `IDAX_sandbox/build/opt19-next/integrated`。构建名、镜像名和回执中的旧标识属于数据身份，迁移后仍按原值读取。

## 已有构建时

用 `evaluation/run.sh init` 生成目标。在仓库根核对两份安装、锁定脚本和图。下例只读配置，不会写入锁或运行 VM。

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

## 缺失安装时

这些适配脚本按依赖顺序生成不同的构建制品。它们共用一套评测入口。只执行缺失步骤，不能覆盖已签收安装。独立构建使用锁定的 vendor 源树、离线 Cargo、musl 及已准备的工具盘。

| 产物 | 构建模块及参数 |
| --- | --- |
| 上游与公平 I/O 适配 | `evaluation.setup.provision`、`evaluation.setup.build_integrated` |
| 交接计数、显式 ZERO 与可配置 broker | `evaluation.setup.build_integrated --hf-next`、`evaluation.setup.build_hf_zero --batch hf-zero-pte`、`evaluation.setup.build_performance` |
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

已在隔离副本验证补丁和定向单测。尚未从空目录重建完整安装，未用新 VMM 重测应用成本。现有[实测结果](../../improvements/handoff/results/ACCEPTANCE.md)仍对应旧安装。
