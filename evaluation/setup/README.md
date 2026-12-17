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

使用 `/usr/bin/python3 -Bu -m 模块名` 运行。已安装版本的四个旧构建路径只允许映射到同名且摘要完全一致的源文件，见[锁定逻辑](../checkpoint/suite.py)。整理后新批次的脚本摘要和路径会变化，禁止续写整理前的锁定批次。

**已知限制**见[验收记录](../../improvements/handoff/results/ACCEPTANCE.md)。在本机锁定的 Firecracker 源树上可以应用 [VMM 补丁](next_memory.patch)。重新生成 `memory.rs` 时存在 `private_file` 与定向丢弃补丁冲突。新环境要先核对兼容性和重测 ZERO 安全性。这里没有宣称已通过从空目录完整重建。
