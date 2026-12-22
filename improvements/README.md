# 优化阶段与验收

[生效开关](STATUS.md) · [评测入口](../evaluation/README.md) · [旧路径对照](REFERENCES.md) · [验收模板](ACCEPTANCE_TEMPLATE.md)

## 当前研究问题

**[标准 KVM 上的 IDAX](standard-kvm/results/ACCEPTANCE.md)通过共享、隔离和同机恢复验证，未达到定制内核 K 的性能门槛。** 原宿主使用 B，显式 `--host-source off`。候选 O 仅保留为实验。常规 C 仍要求扩展。

| 顺序 | 执行文档 | 交付与边界 |
| --- | --- | --- |
| 1 | [定制内核基线](standard-kvm/PLAN.md) | 已冻结并[复算](standard-kvm/results/MEASUREMENTS.md)两张零等待图和三种 4 MiB 读窗，见[基线数据](standard-kvm/results/BASELINE.md) |
| 2 | [切换持久默认内核](standard-kvm/BOOT.md) | [重启交接](standard-kvm/results/BOOT.md)已完成，实测运行 `6.19.9+`。K 保留为手动回退项 |
| 3 | [重启后优化与验收](standard-kvm/OPTIMIZATION.md) | [小样](standard-kvm/results/SCREENING.md)与干净嵌套宿主通过。O 的[三轮正式比较](standard-kvm/results/RESULTS.md)通过 3/7 项主指标。另列[冷映射](standard-kvm/results/COLD.md)和[复算](standard-kvm/results/AFTER.md) |

本阶段的[追加实验](standard-kvm/results/NEXT.md)分别核对单页解析、短段提示和恢复选页。以原 O 为同启动对照，单列读窗、含打开关闭的时间和恢复诊断。保留原三轮结论。
[同机 AgentENV 小样与组合版](standard-kvm/results/PARITY.md)记录三轮读写对照、空闲页报告、RAM 扫描和恢复等待。当前只保留显式实验，尚未满足扩大真实任务的条件。
[启动与快照等待优化](standard-kvm/results/TUNING.md)复核本地 HTTP、键盘应答和 RAM 发布。五图合计缩短，仍有随机读和写入回退，保留显式安装。
[覆盖写与冷启动拆分](standard-kvm/results/SPLIT.md)定位输入页缺页、写回等待和 guest 引导工作。[同机筛选](standard-kvm/results/SPRINT.md)中 slim 冷启动接近 AgentENV，写和增量保存仍超限。标准 KVM 两代文件槽验证通过，尚未接入 ext4。
[父 VM 等待](standard-kvm/results/PARENT.md)记录首批基底预读、两轮对照和读取回退。已撤销按需文件后备与原位提交实验，保留此前原型。
[冷启动、恢复和冻结](standard-kvm/results/LIFECYCLE.md)记录整盘读延迟、准备阶段的镜像层写回、broker 元数据缓冲和 guest 内加速 RCU。均为独立实验。
[已制备镜像的冷启动复核](standard-kvm/results/ACCEPTANCE.md#已制备镜像的冷启动复核)区分制备、冷态检查和启动请求。

[上轮同机开关实验](unpatched-host/results/ACCEPTANCE.md)中 Ruff 通过，Django 恢复六对均变慢，四对超过 10%。原版 Linux 6.19.9 嵌套宿主通过共享、隔离和重读。当轮未做裸机换核。[原计划](unpatched-host/PLAN.md) · [环境与复算](unpatched-host/results/MEASUREMENTS.md) · [换核能力复核](unpatched-host/results/REVIEW.md)

## 仍在使用的证据

| 研究问题 | 结论与对照 |
| --- | --- |
| 宿主与文件后备 DAX | [Shale 对照](shale-comparison/results/ACCEPTANCE.md)确认 C 覆盖后能共享新版页。缺少 Shale 实现，整链计时 0/10。[三种 pmem 路径](shale-comparison/results/ACCEPTANCE.md#三种-pmem-路径的复核) · [复算](shale-comparison/results/MEASUREMENTS.md) |
| 分叉后能复用多少写入 | [多图与未保存分支](post-fork-sharing/results/BRANCHES.md) · [七轨迹](post-fork-sharing/results/TRAJECTORIES.md) · [写入者](post-fork-sharing/results/WRITERS.md)。[写回前检索](history-reuse/results/SEARCH.md)能找到候选，[扩大查询](history-reuse/results/FOLLOWUP.md)后文件与块分组覆盖接近，尚无实际少写证据 |
| 旧后备何时能释放 | [文件生命周期](file-lifecycle/results/ACCEPTANCE.md)没有支持按文件重排。[跨根压实与设备释放](version-reclamation/results/COMPACTION.md)保留为显式实验。[首次写](version-reclamation/results/WRITES.md) · [回收验收](version-reclamation/results/ACCEPTANCE.md) |
| ext4 能否直接交出原页 | [未初始化块](page-cache-ownership/results/EXT4.md) · [普通写回与两代重读](late-block-binding/results/BASELINE.md)。[内容相同](late-block-binding/results/CONTENT_OVERLAP.md)不足以证明原页转交 |
| 交接成本与默认选择 | [整图证据](evidence/README.md) · [文件修改与重读](handoff/results/behavior.md) · [冻结机制](handoff/results/MECHANISMS.md) · [整体成本](handoff/results/RESULTS.md) · [交接验收](handoff/results/ACCEPTANCE.md) |

## 历史阶段

已完成的研究按问题合并查阅。原计划、验收引用的数据和仍在使用的复算脚本保留原路径。

- **共享与历史复用**　[分叉计划](post-fork-sharing/PLAN.md) · [探索](post-fork-sharing/EXPLORATION.md) · [诊断验收](post-fork-sharing/results/ACCEPTANCE.md) · [封层计划](history-reuse/PLAN.md) · [原方案](history-reuse/OPTIMIZATION.md) · [首轮归档](history-reuse/archive/README.md) · [写回前探索](history-reuse/EXPLORATION.md) · [离线验收](history-reuse/results/ACCEPTANCE.md)
- **布局与回收**　[生命周期计划](file-lifecycle/PLAN.md) · [布局核账](file-lifecycle/results/MEASUREMENTS.md) · [回收计划](version-reclamation/PLAN.md) · [逐根复算](version-reclamation/results/MEASUREMENTS.md)
- **映射与写回**　[工作集计划](performance/README.md) · [写回与交接](handoff/README.md) · [复算](handoff/results/MEASUREMENTS.md) · [原页交接](page-cache-ownership/README.md) · [延迟块绑定](late-block-binding/PLAN.md) · [Shale 对照计划](shale-comparison/PLAN.md)
- **目录与证据**　[首次整理](evidence/results/ACCEPTANCE.md) · [历史子阶段精简](evidence/results/ACCEPTANCE.md#历史子阶段精简) · [阶段合并](evidence/results/ACCEPTANCE.md#阶段合并)

阶段新增内容遵循[项目协作约束](../AGENTS.md)。
