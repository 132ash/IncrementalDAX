# 评测目录与技术文档整理验收

2026-12-24 · Codex · 基线 `59ddc6f7` 及整理前工作区内的五图、论文与验收材料

**整理通过。** 保留现行执行器、构建选择、冻结输入与历史证据。清理范围为 `evaluation/`、`improvements/` 和 `docs/`，其他目录只修正引用。未更改系统默认开关或已定计划。

## 目的与结果

验收要求是现行入口仍可用，复算输出与旧表一致，冻结图、计划和已发布结果的摘要不变。按 `git ls-files --cached --others --exclude-standard` 中实际存在的文件计数，包含未提交的阶段材料，排除本地构建与缓存。

| 范围 | 整理前 | 整理后 | 维护位置 |
| --- | ---: | ---: | --- |
| `evaluation/` 顶层子目录 | 7 | 5 | [工作负载](../../../evaluation/workloads/README.md)、[检查点](../../../evaluation/checkpoint/README.md)、[构建](../../../evaluation/setup/README.md)、[宿主运行时](../../../evaluation/AgentSandboxBench/README.md)及当时原址保留的 `optimization/`（两份计划后续已[按原文归档](../../REFERENCES.md#只读计划)） |
| `evaluation/` 文件 | 245 | 231 | `file_io` 并入 [checkpoint/files](../../../evaluation/checkpoint/files/README.md)，原有三个 `file-*` 子命令不变。移除独立 Shale 原型和旧缓存补丁 |
| 其中宿主运行时脚本 | 40 | 15 | 移除暂停式校准、全量页帧取证和旧磁盘执行器。保留写锁、空间保护、冷态核验、cgroup 和独立页探针。旧校准配置在准备前拒绝 |
| `improvements/` 文件 | 215 | 193 | 九个通用模块、十三个测试模块和一个 C 夹具迁入评测目录。另拆出[逐波统计](../../../evaluation/workloads/runner/waves.py)和通用测试。保留批次审计、固定顺序、判定条件、计划与回执说明 |
| `docs/` 文件 | 40 | 19 | [论文主线](../../../docs/design/08-paper-narrative.md)统一讲设计。上游差异并入[源码地图](../../../docs/implementation/01-codebase-guide.md)，工作负载只在评测目录维护，[证据索引](../../../docs/evaluation/README.md)列出计量边界与历史输入 |

旧文件可按[路径索引](../../REFERENCES.md)从相应提交读取。保留独立原型的历史实现和实验方法，用于核对受控实验。另有历史构建仍被现行构建链、选项或回归引用，未按文件名批量删除。

## 验证与取舍

- 在仓库根执行[入口和回归命令](../../README.md#历史验收与复算)。整理前入口 17 项，其他 447 项及 15 个子测试。旧的两个 `test_report.py` 同名，基线需使用 `--import-mode=importlib`。阶段测试改名并分离通用用例后，默认收集通过入口 24 项、其他 450 项和 15 个子测试。新增检查涵盖报告路径、探测参数、退役配置、映射解析及历史输入锁。
- `evaluation/run.sh check` 的五图和四条片段与整理前逐字节相同。普通 `init` 的片段构建锁通过。普通 A 和 `--standard-wake buffered --guest-expedited` 的 C 均匹配[五图构建号](../../agent-rollout/results/tables/builds.csv)。
- [宿主输入锁](../../standard-kvm/results/MEASUREMENTS.md)原来记录 `evaluation/file_io/fixture.c`。新路径的 14 份代码和夹具与原路径逐字节相同。按原编译参数重建的静态 `fixture` 与 K 锁摘要相同，通过 4 MiB 文件创建与读取。24 个退役宿主脚本逐一核对原锁和冻结副本。`kvm-probe stock` 从仓库外执行，输出与原 `host.json` 一致。
- [父代修改页的去向](../../standard-kvm/results/EVIDENCE.md#父代修改页的去向)从公开区间表重算。按最终状态分类合计 431,985 页，避免重复统计先读后截断的页。

## 回执复算

使用原测量机的独立批次，所有输出写入仓库外的新目录。沿用[复算命令和输入结构](../../../evaluation/checkpoint/README.md#离线复算)。`writer-report` 和 `branch-report` 仅读取解包后的私有观测，后者用 4 个进程核对 Django 两图和 Ruff 两图。按文件名用 `cmp` 或 `diff -r` 核对全部输出。

| 回执 | 对照 | 逐字节一致 |
| --- | --- | ---: |
| `edges-report`、`layout-report`、`retained-report` | `9838113c:improvements/file-lifecycle/results/` | 7 + 4 + 2 张表 |
| `content-report`、`writer-report`、`branch-report` | `9838113c:improvements/post-fork-sharing/results/` 及其 `writers/`、`branches/` | 3 + 6 + 5 张表 |
| [K、B、O 对照](../../standard-kvm/results/MEASUREMENTS.md#复算命令) | `9838113c:improvements/standard-kvm/results/after/` | 15 张表 |
| [五图全量复算](../../agent-rollout/results/REPRODUCE.md) | 整理前的公开汇总、`tables/` 和 `figures/` | 汇总、18 张表和 5 幅图 |

## 边界与清理

本次没有性能测量。仅在标准宿主做空 VM 能力探测，未启动 guest、模型或整图服务，未切换到定制内核或重新运行在线追踪。若更改实际采集、恢复或隔离逻辑，应先做对应的最小真实样例，历史复算只证明既有回执仍可核验。

`python3 -B idaxfs/scripts/check_layout.py`、文档章节与行号核对、脚本导入、`git diff --check` 均通过。对照整理前摘要检查[清单](../../plan_paths.json)中的 15 份计划、[真实任务计划](../../agent-rollout/PLAN.md)、冻结图、原始证据表和五图输出，均无变化。

本批空 VM 句柄已关闭，无新增进程、快照、挂载或持久映射。临时解包、夹具、样例和复算输出已清理。原批次未改写。旧原型仅存的本地构建及许可证保留在忽略目录 `evaluation/.artifacts/shale/build/`，未纳入版本库。
