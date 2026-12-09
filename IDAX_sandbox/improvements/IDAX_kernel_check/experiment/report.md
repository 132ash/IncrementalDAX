# IDAX_kernel_check 实机验收

2026-12-10（Asia/Shanghai）。**计划四项任务完成，最终必跑用例全部 PASS。** 本轮只做小规模功能与观测验收，不作为性能排序或大规模论文结果。宿主仍为 `6.19.9-idax-asb-host`；未修改内核、GRUB，未重启。

修复前精简证据见 [smoke-summary-before-perf-fix.json](smoke-summary-before-perf-fix.json)，最新补充验收见文末及 [smoke-summary.json](smoke-summary.json)；内核证明见 [guest-census-attestation.json](guest-census-attestation.json)。原始命令、target、输入映射、所有成功与失败记录保留在 `evaluation/AgentSandboxBench/.artifacts/kernel-check/`，不入 Git。

**内核与 Census。** 用既有 Guest 构建配置做独立 Kbuild `layout.o` 编译与常量提取；四项偏移断言为 `64/24/0/0`，KPF 位为 `5/12/14/16`，所需配置与 `vmemmap_base` 均已核验。可用 [verify_guest_census_layout.py](verify_guest_census_layout.py) 重复编译证明。Guest SHA256 固定为 `125992f97999997b6140ec60b073c6badbea490c85137be684c50dd566c36f53`；helper 内容与内核均强制哈希绑定，配置及 vmlinux 未被编译探针改变。

真实 VM 的 4 MiB 文件两次均覆盖 1,024 页，Guest Census 与逐页 Host PFN 的交集均为 1,024；普通文件页分别为 10,050、10,278，普查耗时约 192–193 ms。helper 以模块 `census()` 调用，JSON 契约与上传路径已实测。

**构建与离线门禁。** 两套 apply 脚本重复执行通过；`idax-native`、`uvm-ublk-daemon`、`aenv`、AgentENV server 的 release/offline 构建通过。实际 server 位于 `IDAX_sandbox/build/cargo/release/server`，与运行器一致；Firecracker 和 Guest 使用既有构建。最终通过 42 项 Rust 测试、7 项 Python 分叉测试及来源身份测试；移除嵌套 `.git` 后，平台离线入口和全量 unittest 均通过 269 项测试。仓库卫生门禁 PASS；既有脚本数量及三个不可达入口的提示仍保留，未降低阈值。

**Smoke 1：五后端 cold-grpo。** 每后端 1 轮、2 个 rollout、`fixed:2`、`calibrated`。严格匹配冻结退出码、关键输出与最终文件哈希；冻结轨迹本身包含预期非零退出，PASS 不表示其中每条 pytest 都零失败。

| 后端 | 结果 | 用例耗时 s | 存活 VM 观测 file_cache_pfn_bytes | PFN 暂停 s |
|---|---|---:|---:|---:|
| overlaybd-preserve | PASS | 164.38 | 4202340352 | 4.511 |
| overlaybd-damon | PASS | 169.29 | 4202340352 | 4.621 |
| idax-static-base | PASS | 183.83 | 45056000 | 3.948 |
| idax-full | PASS | 178.47 | 45592576 | 4.084 |
| overlaybd-ksm | PASS | 167.30 | 4202340352 | 4.597 |

只有 DAMON 后端启用 Guest reclaim（`Y` 且 `kdamond_pid>0`）；其余均 `N/-1`。KSM 后端逐 VM 确认 `ksm_merge_any=yes`、`ksm_mergeable=yes`，观测到合并页与 ksmd CPU 0.90 s，运行后恢复原 sysfs 设置。全部 CPU 账本完整、服务资源清理通过。

这里的 PFN 暂停实测最高 **4.621 s，未达到 1 s 预算**，不能宣称观测开销达标。完整准备、暂停与总观测耗时保留在 JSON。早期 cold 的 `all_done` 点已无存活 VM，旧代码记录 null；已修为已观测空集 0，单测及后续实机验证通过，原始历史样本未改写。所有存活 VM 校准点均为非 null。

**Smoke 2：三后端分支 audit。** 从 Xarray 冻结 `early_1/early_2` 路径提取共同前缀，1 父 + 2 子，保留三 VM 至终点；增加独立 4 KiB 标记验证，原任务代码修改与退出判据保持一致。

- Static-DAX：`incremental_seal=false`、handoff 关闭、交接页数为 0；每 VM 抽查的 64 个 Python 基础页均来自 slot 0，三者 inode 与逐 offset 的 Host PFN 一致。父子标记分别为 `parent/node-1/node-2`，占用三个独立 PFN；运行期写入保持普通 RAM 页。
- IDAX-full：`incremental_seal=true`、handoff 开启，实交接 11,729 页；父标记进入 DAX，子写入仍独立。`capture-timing.json`、`ram-export.json` 和 `offset→GPA→HVA→Host PFN` 校验齐全；native body/index 与 RAM snapshot 账本均非零。GC 共 98 次采样、回收 5 个过期文件、零错误。
- 每后端终点核对 195 个文件页；两条子分支的最终补丁在三后端之间逐字节相同，SHA256 分别为 `452963737ff3dc5982b56efef82b4271b342692b2d617aa626f36f0a38b63e86`、`a56b4df23ea7b095e12e5689585ae0c4005cb8477bb0ea84c3de04479f6b27f7`。

**Smoke 3、4。** 密度 `counts=1,2` 在实际 16 GiB `memory.max`、swap=0 下均 PASS、OOM=0；`host_density` 返回已测下界 2，并未测得饱和点。预取参数 `IDAX_RESTORE_PREFAULT_BYTES=0/131072` 两档均 PASS，逐子分支 `child_restore_windows` 回读预算一致，实际预取字节数在预算内。论文 CLI 正常产出 `measurements.csv`、`statistics.csv`，6 项审计（内核、I/O、CPU、native/RAM 分账、think time、清理与失败保留）全部 PASS；共收录 18 个原始样本，包含全部 6 个 smoke 失败尝试，未跑图项为 `NO_DATA`。

**实机修复及回归。**

| 暴露问题 | 修复与验证 |
|---|---|
| sudo 后 HTTP registry 配置缺失、受限 daemon 无法穿越 home | 显式 regctl 配置，服务保留工作区组；回归配置缺失与组身份 |
| CPU 频率 sysfs 异步回读造成假失败 | 1 s 有界回读，恢复原文本；覆盖延迟成功与超时 |
| 宿主无 GNU build ID、bpftrace 找错分离构建头文件 | 用 live BTF SHA256 + boot ID 标识，保留源码匹配未验证；解析真实 source/build，拒绝损坏 notes |
| 冻结 `cat \| head` 在 pipefail 下偶发 SIGPIPE 141 | 只对精确命令哈希排空有限输入，保留 pipefail、原退出码及精确 stdout 哈希；回归上游非零错误仍传播 |
| 仅开启 KSM sysfs 并未注册 VMM 内存 | 使用进程级 PR_SET_MEMORY_MERGE 包装启动并强制读回；旧假阳性标为无效失败，保留原结果后重跑 |
| Static-DAX 与共享索引不能接受临时目录别名 | upper 目标、发布与克隆目录规范化，保持越界拒绝和 hardlink inode 校验；覆盖别名及连续两代克隆 |
| GC 把别名形式的存活索引视为垃圾 | 存活根和绑定统一规范化；回归保留活文件且仍回收死文件；真实分叉 GC 零错误 |
| 启动/快照根因被临时日志清理或监控 404 掩盖 | 启动错误附 native 日志；监控重启失败作为附注，保留原快照异常；补异步回归 |
| 参数与观测只声明、缺少回读 | 补 DAMON worker、内存墙、预取预算回读及空 VM Census 0；敏感性允许冻结轴值子集 |
| 子仓库工具误把主仓库文件算入本目录 | Git 路径前缀过滤并补嵌套仓库回归；更新全局严格 `<1 MiB` 门禁与生成物忽略规则 |

失败历史：Census 01–04、cold 01/04、tree 01/02/03/05 均保留；成功验收分别为 Census 05、cold 02/03/05/06/07、tree 04/06/07。其中 cold 04 原 PASS 因缺少实际 KSM 注册而撤销，原 JSON 另存。未跳过断言或删除失败样本。

**来源、清理与提交。** 镜像源 digest 为 `c05101ef7105599eca1b7d15279a2928ac5453876cd2b83008deb9165d752655`，与冻结任务及 `source-fixture.json` 一致；已有只读 ext4 导入物的本地 manifest 为 `b2c1df8ab4a1a4396a27e6123a7d746bd37c592f85d2642e67a0dde1f2adde8b`，两者含义不同，已记录转换来源。冻结输入 digest 与分支计划哈希见摘要。

导入前先保存 [PROVENANCE.md](../../../../evaluation/AgentSandboxBench/docs/adapt/PROVENANCE.md)，原 HEAD 为 `015c936a0baf00258a4ed77f41214351849338a9`。嵌套 `.git` 已迁入忽略的本地历史备份，原路径不存在，`evaluation/` 无 gitlink。只显式暂存授权路径；内容门禁 `--index` 零违规，所有入库文件严格小于 1 MiB。主分支 `sandbox` 的提交包含本报告；远端提交号以 Git 历史为准。

所有用例服务清理已验证；最终无本轮 Firecracker、ublk、idax-native、实验 cgroup 或短路径残留。128 个 CPU policy 的 384 项设置及 KSM 原值恢复；本轮启动的 registry 已恢复 `exited`。临时服务、镜像缓存与 socket payload 已删除，原始日志及逐页证据保留；磁盘剩余 104.81 GiB。最终仓库仅保留原有 baselines 子模块脏状态，未暂存其改动。

**2026-12-10 补充修复：缓存隔离与 PFN 暂停预算验收。** 最新核心矩阵的全部硬门禁 PASS。修复前摘要逐字节保存在 [smoke-summary-before-perf-fix.json](smoke-summary-before-perf-fix.json)，[smoke-summary.json](smoke-summary.json) 现为修复后的最终结果。用 `python3 IDAX_sandbox/improvements/IDAX_kernel_check/experiment/verify_perf_fairness.py evaluation/AgentSandboxBench/.artifacts/perf-fairness-fix/optimized` 可只读复核这些门禁。

镜像转换移到独立 `asb-prep-*` cgroup；第一次 OverlayBD / IDAX 预备分别耗时 29.40 / 48.64 秒。之后按构建/镜像身份复用数据与索引的硬链接，为每轮生成私有 JSON、重建 native catalog 身份键。关闭预热服务后执行 sync、drop_caches、fadvise 及裸 mincore 验证，再创建被测 `asb-eval-*` cgroup。最终各轮启动前共享 backing 驻留均为 **0 B**，结束后共享 inode/版本及 NativeBlockGC 隔离检查通过。

| 后端 | 2 VM memory.peak：修复前 → 后，GiB | 刚就绪 file_cache PFN：前 → 后，MiB | 本轮最大 PFN 暂停，ms |
|---|---:|---:|---:|
| overlaybd-preserve | 10.052 → 2.260 | 4007.66 → 67.34 | 444.67 |
| overlaybd-damon | 10.052 → 2.266 | 4007.66 → 67.34 | 436.48 |
| overlaybd-ksm | 10.051 → 2.129 | 4007.66 → 67.34 | 505.15 |
| idax-static-base | 10.051 → 1.604 | 42.97 → 43.47 | 618.27 |
| idax-full | 10.051 → 1.618 | 43.48 → 43.39 | 622.58 |

OverlayBD 刚就绪的 `overlaybd.commit` 驻留最高 **8 KiB**，远低于 64 MiB 门禁；原始污染文件为 4,131,740,672 B（3,940.34 MiB）。表中的 MiB 均按 2²⁰ 换算：修复前 `file_cache_pfn_bytes=4,202,340,352` 对应 4,007.66 MiB。修复后的刚就绪并集约 67 MiB，低于计划中约 100–600 MiB 的估计下沿，按真实 PFN 如实保留；它与 IDAX 同处几十 MiB 量级，不再含整份转换写缓存。

calibrated/audit 的 cold-grpo 在整组工具动作完成后、全部 VM 回收前采样 `before_final_retire`（每后端实际 2 VM）；之后 `all_done` 为已回收空集 0。`terminal_sample_policy` 明示这一生命周期变化，论文导出分组区分旧提前回收策略，不能直接混合内存时间积分。

8 worker 复用已编译的 BPF 程序、映射和 syscall tracepoint。宿主禁用 perf event 后仍保留 kprobe 插桩，因此 filemap kprobe 仅在驻留区间查询时挂载、恢复后卸下，不在里程碑间重编。裸 mincore 预筛冷页，驻留区间按 256 页间距合并、65,536 页上限拆块，共享队列并发处理。私有结果表用批量读取并删除直接生成 NumPy 列，消除旧 token 全表重复扫描；8 种解码状态与原逐行实现逐字段相等。暂停期间只保留内存结果，JSON 和 audit 的 `.bin` 均在恢复后写入；calibrated 不写 `.bin`，观察者文件 FD 在恢复前释放。

| 分支 audit 后端（1 父 + 2 子） | 修复前最大 PFN 暂停，ms | 修复后最大 PFN 暂停，ms | 逐页与最终输出校验 |
|---|---:|---:|---|
| idax-static-base | 5151.86 | 847.45 | PASS |
| idax-full | 5084.95 | 849.18 | PASS |
| overlaybd-preserve | 7206.63 | 704.61 | PASS |

所有核心冒烟共 30 个 PFN 点，其中 23 个有存活 VM，全部 `within_one_second=true`。PFN 暂停最高 **849.18 ms**，连同逐页审计暂停最高 **856.48 ms**；复用后的 `preparation_ns` 最高 **2.72 ms**，`census_to_pause_ns` 最高 **2.84 ms**。首次探针预备单独计账，Census 在 READY 之后并发执行。硬门禁 <1 s 达标；可选 <0.5 s 目标并非每点达成。

分支审计重新核验 Static-DAX 的 slot 0 共享与无增量 handoff、IDAX-full 的增量封层与实际 handoff、父子标记的独立 PFN，以及三个后端最终补丁逐字节一致。NativeBlockGC 共 53 次采样，错误 0，回收 5 个文件。密度在实际 `memory.max=16 GiB`、swap=0 下 N=1/2 均 PASS、OOM=0，仍只报告已测下界 2。`paper --audit` 收录最终矩阵 10 个样本，六类审计均 PASS，CSV 与图表保留在忽略目录。

全量离线入口和 **283 项单元测试 PASS**。新增测试覆盖预热/清冷/cgroup/计时顺序、硬链接与私有元数据、全部解码状态、冷页跳过、单文件多 worker 分发、跨里程碑复用、恢复后写盘、并发 Census 与终态采样。最终宿主进程、ublk、实验/prep cgroup、短路径无残留；128 个 CPU policy 的 384 项设置和 KSM 原值恢复，registry 恢复 exited。

开发期原始记录完整保留在 `evaluation/AgentSandboxBench/.artifacts/perf-fairness-fix/`：两次短路径解析失败、一例写入租约拒绝，以及尚未批量清空 BPF 表时的分支暂停超标（最高 1.262 s）。最终验收使用其 `optimized/` 下的全新五后端 cold、三后端 tree、density 与 paper 矩阵；旧记录未覆盖、未删除，最新摘要单列被拒绝的开发尝试。既有 `kernel-check/` 与本报告前半段仍是修复前对照。

本次仅显式暂存修复、测试和验收文档共 20 个文件。`check_git_contents.py --index` 零违规，最大入库 blob 为 991,537 B（严格小于 1 MiB）；未暂存 `baselines/`、`.artifacts/` 或原有无关改动。共享只读预热缓存和全部原始证据保留在本地忽略目录，供后续复用与核查。
