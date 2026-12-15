# AgentSandboxBench 下一步实验平台改进计划（Codex 执行规范）

> 历史平台记录。当前入口见[三任务步骤](../../../README.md)，计时和对照条件以[本轮实测](../../../../docs/evaluation/results/FAIR-RESULTS.md)为准。

> 2026-12-09：Step 0 精简及内核 A.4/A.5 已完成，M1–M6 软件实现与离线验收已交付。模块对应、测试、运行配置及尚需实机测量的边界见 [EVALUATION_PLATFORM_STATUS.md](EVALUATION_PLATFORM_STATUS.md)。原精简记录见 [CONSOLIDATION_STATUS.md](CONSOLIDATION_STATUS.md)，内核验收见 [KERNEL_BUILD_STATUS.md](KERNEL_BUILD_STATUS.md)。

> **本文定位**：面向 **Codex** 编写的可直接分阶段执行的工程改进计划。目标是把 `evaluation/AgentSandboxBench` 升级为 **IncrementalDAX 论文 Evaluation 的统一实验编排、观测与分析平台**，无缝支持 [docs/evaluation/archive/planning/evaluation-guide.md](../../../../docs/evaluation/archive/planning/evaluation-guide.md) 中定义的 **6 类 Baseline（不含 DeltaBox）**、**8+3 跨领域真实 Workload** 与 **5 种真实 RL Rollout 模式**。
>
> **内核更换已独立拆出**：宿主机（Host）与客户机（Guest `6.19.9`）的内核编译、安装与重启步骤全部独立在 [KERNEL_UPGRADE_RUNBOOK.md](./KERNEL_UPGRADE_RUNBOOK.md) 中。**Codex 在本计划中仅负责平台软件层改造、配置抽象、IDAX 适配与自动化测试，不执行宿主机内核安装、GRUB 修改或系统重启。**

---

## 0. 全局约束与 Codex 执行红线

在执行以下任意 Milestone 时，必须严格遵守：

1. **回归门禁不可破坏**：每次改动后必须保证现有离线套件全部通过：
   ```bash
   cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
   bash scripts/check-platform-offline.sh
   python3 -B -m unittest discover -s tests -p 'test_*.py'
   ```
2. **禁止覆盖历史资产**：不得删除、覆写或修改 `IDAX_sandbox/results/`、`IDAX_sandbox/improvements/`、`docs/records/` 及既有冻结 `configs/platform-*.json` 的默认行为；所有新能力采用新增模块、向后兼容的可选参数或新配置文件暴露。
3. **测试先行与离线可测**：每个 Milestone 必须配套新增 `tests/test_<feature>.py`（使用合成目录/假 `/proc`/mock CLI，不依赖真实 KVM/Docker/公网），并将新测试加入 `scripts/check-platform-offline.sh`。
4. **安全隔离红线**：不得修改或触碰非当前实验 cgroup / 非自有容器的进程；严禁自动清理他人磁盘卷或关闭宿主级磁盘保留守卫（`HOST_RESERVE = 20 GiB`）。
5. **诚实口径**：不把 `same-path-fanout` 标注为异构分支；不把 `Guest Cached` 等价于 Host PFN；不把 native 文件层收敛与 RAM 快照祖先链混为一谈。

---

## 1. 总体改进架构与 Milestone 依赖图

```mermaid
flowchart LR
  K["[人工独立执行]<br/>KERNEL_UPGRADE_RUNBOOK.md<br/>Host+Guest 6.19.9"] -.->|"仅在实机验证阶段需要"| M5
  M1["M1 (P0)<br/>内核能力探测 + CgroupDirectBinding<br/>+ 5 类 Backend Profile"] --> M2["M2 (P0)<br/>IDAX 共享层并行 PFN 观测<br/>+ 三档监测 + 宿主总 CPU"]
  M1 --> M3["M3 (P0/P1)<br/>统一 Workload 规范<br/>+ 接入 3 项增量王牌任务"]
  M2 --> M4["M4 (P1)<br/>通用 DAG/Tree Rollout Engine<br/>+ 确定性 Think-Time 注入"]
  M3 --> M4
  M4 --> M5["M5 (P1)<br/>多维 Matrix + 内存墙饱和密度<br/>+ 敏感性/KSM/隔离自动化"]
  M5 --> M6["M6 (P2)<br/>论文图表聚合与反踩坑自动审计"]
```

*(注：M1–M4 及 M5–M6 的全部代码实现与离线单元测试均不阻塞于内核更换，可立即由 Codex 顺序推进。)*

---

## Milestone 1（P0）：内核能力解耦、非 Docker 后端绑定与 5 类 Backend Profile

### 目标
打破 `AgentSandboxBench` 当前对 `Linux 6.1.175`、`/proc/asb_pagecache` 和 `docker inspect` 的硬绑定，使同一套观测与调度代码可无缝驱动 **物理机直跑的 `IDAX_sandbox`（`6.19.9`）** 以及原有容器化 `AgentENV`（`6.1.175`），并抽象出 5 类标准化 Baseline Profile。

### 具体改造清单

1. **新增内核能力探测模块 `scripts/kernel_capabilities.py`**：
   - 提供 `detect_guest_capabilities(release, proc_root, sys_root)` 与 `load_kernel_profile(path)`；
   - 支持兼容 `6.1.175*` 与 `6.19.9*`（含 `6.19.9-idax-firecracker`、`6.19.9-idax-asb-guest`、`6.19.9-idax-asb-guest-diag`）；
   - 通过探测 `/sys/module/damon_reclaim/parameters/enabled` 和 `/proc/asb_pagecache` 决定能力位：`has_damon_reclaim: bool`、`has_asb_pagecache: bool`、`has_kcore: bool`；
   - 新增配置模板 `configs/kernel-profile.json`（记录 `guest_kernel_path`、`expected_release_prefix`、`damon_supported`、`asb_pagecache_supported`）。

2. **解除既有脚本中的 `6.1.175` 硬编码断言（保持向后兼容）**：
   - 核查并重构以下文件中的硬断言，改为接受可选 `allowed_kernel_prefixes=('6.1.175', '6.19.9')` 或使用 `kernel_capabilities.py`：
     - `scripts/guest_damon_control.py`（当前第 37 行写死 `assert fields['kernel'] == '6.1.175'`）
     - `scripts/guest_task_damon.py`（当前第 45 行写死 `os.uname().release == '6.1.175'`）
     - `scripts/light_prettier_rollout.py`（当前第 19 行写死 `6.1.175-asb-cache-v3`）
     - `scripts/live_task_cache.py` / `scripts/rollout_cache_sessions.py` / `scripts/collect_snapshot_child.py`（将 `expected_kernel` 放宽为前缀或能力校验；当 `has_asb_pagecache=False` 且未显式请求逐页事件流时，优雅跳过 `/proc/asb_pagecache` 而不报错退出）
     - `scripts/guest_page_cache_control.py`（无 `/proc/asb_pagecache` 时支持回退读取 `/proc/meminfo` 的 `Cached`/`Active(file)`/`Inactive(file)` + `/proc/vmstat` + `/proc/diskstats`，并在 JSON 中显式标注 `cache_source: "meminfo_fallback"` vs `"asb_pagecache"`）。

3. **扩展 `scripts/host_sandbox_monitor.py` 支持非 Docker 进程直跑**：
   - 保留现有 `Binding(container, raw, ...)`（默认兼容原有 Docker 容器工作流）；
   - 新增 `CgroupDirectBinding(cgroup_path, raw, service_pid=None, proc_root=Path('/proc'), cgroup_root=Path('/sys/fs/cgroup'))`：
     - 直接校验 `cgroup_path` 存在且非根 `/`（如 `IDAX_sandbox` 的专用 systemd slice 或实验 cgroup）；
     - 复用相同的 `resolve(sid)` 逻辑（扫描 cgroup 下 `firecracker` 进程 + 查询其 `--api-sock` 的 `GET /mmds` `instanceID`），零代码重复；
     - 提供工厂方法 `Binding.from_target(target, raw, ...)`，根据目标配置自动选择 Docker 模式或 Direct Cgroup 模式。

4. **新增统一后端配置与 Baseline 控制器 `scripts/backend_profiles.py`（并在 `IDAX_sandbox` 补齐 `Static-DAX` 开关）**：
   - 定义 5 个标准 Profile（均严守同 MicroVM 隔离边界、不含 DeltaBox）：
     | Profile 名称 | `storage_mode` | DAMON | 宿主机 KSM | IDAX 增量封层/交接 | 关键环境变量 / 配置 |
     | :--- | :---: | :---: | :---: | :---: | :--- |
     | `overlaybd-preserve` | `overlaybd` | `N` | `0` | N/A | `body_direct_io=true`, `free_page_reporting=true` |
     | `overlaybd-damon` | `overlaybd` | `Y`（可配 age/quota/wmarks） | `0` | N/A | `boot_args` 或运行期开启 `damon_reclaim.enabled=Y` |
     | `overlaybd-ksm` | `overlaybd` | `N` | `1`（支持 `default` / `aggressive` 两档参数） | N/A | 在运行前写 `/sys/kernel/mm/ksm/{run,pages_to_scan,sleep_millisecs}` 并在 `finally` 完整恢复（参考 `IDAX_sandbox/scripts/benchmark.py`） |
     | `idax-static-base` | `idax` | `N` | `0` | **关闭**（仅基础 slot 0 共享） | `IDAX_INCREMENTAL_SEAL=off`（跳过运行期 upper 原位封层与 handoff，保持运行期写入在私有块层） |
     | `idax-full` | `idax` | `N` | `0` | **开启**（全部默认生产特性） | `IDAX_BROKER_IMPL=rust`, `IDAX_NATIVE_COMBINED_START=on`, `IDAX_COMPACT_MODE=auto`, `IDAX_COMPACT_SELECTIVE=on` |
     *(另保留消融扩展参数：`idax-no-zeroed`、`idax-no-handoff`、`idax-full-suffix`)*。
   - **最小 `IDAX_sandbox` 联动改动**：检查 `IDAX_sandbox/src/agentenv/broker.rs` 与 `IDAX_sandbox/scripts/broker.py`，增加环境变量 `IDAX_INCREMENTAL_SEAL`（默认 `on`；设为 `off` 时，仅允许基础镜像 slot 0 走只读 DAX 共享，checkpoint/fork 期间不把运行期私有写层晋升为新共享层且不执行 handoff），并补充 `IDAX_sandbox` 对应单元测试。

### 验收标准
- 新增 `tests/test_kernel_capabilities.py`、`tests/test_cgroup_direct_binding.py`、`tests/test_backend_profiles.py` 并全部通过；
- `bash scripts/check-platform-offline.sh` 全绿；
- `IDAX_sandbox` 侧 `cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml` 全绿（若改动了 `broker.rs`）。

---

## Milestone 2（P0）：升级观测体系支持 IDAX 共享层、宿主总 CPU 与三档监测

### 目标
让 `AgentSandboxBench` 的 **925 ms 并行 PFN 去重器** 和 **100 ms 轻测监控器** 原生理解 IDAX 的存储布局与共享语义，同时补齐“宿主机总 CPU 账本”和清晰的三档观测切换。

### 具体改造清单

1. **扩展镜像层枚举与并行 PFN 观测支持 IDAX `native/image.json`**：
   - 修改 `scripts/host_rootfs_layers.py`、`scripts/host_backing_pfn_plan.py`、`scripts/host_backing_pfn_batch.py`：
     - 参照 `IDAX_sandbox/scripts/observe.py:backing_files()`（第 78–102 行），同时探测 `cwd/native/image.json` 与 `cwd/overlaybd/image.json`（若 `native/image.json` 存在，优先将其作为当前 live root，并忽略同沙箱陈旧的 `idax-restored/image.json`）；
     - 解析 `nativeIndex` 指向的 JSON 中的 `sources`（标记为 `idax_native_body`）与 `nodes`（标记为 `idax_native_index`），按 `(st_dev, st_ino)` 纳入共享对象去重清单；
     - 修改进程 VMA 扫描（`vmm_page_evidence.py` / `paused_process_workers.py`）：参照 `IDAX_sandbox/scripts/observe.py:process_pages()`（第 49–51 行），跳过权限 `r--p`、inode 为 `0` 且区间 `>= 1 GiB` 的未映射 DAX aperture 预留空间，避免无意义的巨量空页表扫描。
   - **输出字段增强**：PFN 校准结果明确拆列：
     - `total_host_pfn_bytes`（全 cgroup 进程 + 全部 backing 文件严格 PFN 并集）
     - `file_cache_pfn_bytes`（若开启 Guest 普文件页核对，则含 Guest 普通文件页 + IDAX `sources` 只读正文并集）
     - `idax_native_body_pfn_bytes` / `idax_native_index_pfn_bytes`
     - `ram_snapshot_backing_pfn_bytes`（与 native 层明确分列，用于长链演化双账本）。

2. **补齐“宿主机总 CPU 账本”采集**：
   - 扩展 `scripts/host_sandbox_monitor.py` 与 `scripts/host_file_monitor.py`：
     - 在每个采样点及任务起止边界，读取 cgroup `cpu.stat`（`usage_usec`、`user_usec`、`system_usec`），并按进程 `comm` 分类统计宿主机 CPU 消耗：
       - `firecracker`（VMM）
       - `server`（AgentENV + 进程内 Rust Broker）
       - `idax-native` / `uvm-ublk-daemon`（存储后端）
       - `ksmd`（宿主机全局 `/proc/<ksmd_pid>/stat` 增量，在 `overlaybd-ksm` 模式下必采！）
     - 确保后续论文可以同时汇报 **Guest Tool CPU** 与 **Host Total CPU**。

3. **统一三档监测接口 `--monitor-profile`**：
   - 新增模块 `scripts/monitor_profiles.py`，向所有调度与任务入口暴露统一参数 `--monitor-profile={light,calibrated,audit}`：
     - `light`：100 ms `host_sandbox_monitor` + cgroup `memory.current/stat/peak` + Guest `--light`（零暂停、最小扰动，适合测纯吞吐与尾延迟）；
     - `calibrated`（**论文主矩阵默认档**）：包含 `light` 全量时序，且仅在关键里程碑（例如 `after_setup_ckpt`、`after_fork_ready`、`all_done`）执行 1 次并行 `host_backing_pfn_batch` 去重核对（每次 < 1 s，并在结果 JSON 中单独扣除/标明采样耗时）；
     - `audit`：在 `calibrated` 基础上自动收集 `IDAX_sandbox` 的 `capture-timing.json`、`ram-export.json`、`native-gc-trace.jsonl` 及逐页 `offset→GPA→HVA→Host PFN` 校验结果。

### 验收标准
- 新增 `tests/test_idax_pfn_plan.py`（构造模拟 `native/image.json` + 2 个共享同一 `(dev, ino)` 的假 VM + `>= 1 GiB` 空 VMA，验证去重精确且跳过预留区间）；
- 新增 `tests/test_host_cpu_accounting.py` 与 `tests/test_monitor_profiles.py`；
- 全量离线测试通过。

---

## Milestone 3（P0/P1）：统一 Workload 注册规范与接入增量王牌任务

### 目标
统一管理 `AgentSandboxBench` 已有 5 个外部任务、`IDAX_sandbox` 已有 3 个 SWE 任务，以及 [docs/evaluation/archive/planning/candidates.md](../../../../docs/evaluation/archive/planning/candidates.md) 中精选的 3 个**运行期增量热集王牌任务**，形成标准化、离线确定、可跨 Baseline 公平对比的 **Tier-1 8 任务主库**。

### 具体改造清单

1. **建立统一 Workload 清单与加载器 `scripts/workload_registry.py` + `configs/workloads/`**：
   - 统一描述格式（每个任务一个 JSON 配置，如 `configs/workloads/<task_id>.json`），包含必填字段：
     - `task_id`、`category`（`swe` | `data-io` | `env-build` | `ml-runtime`）、`tier`（`1` | `2`）
     - `image`（本地固定 digest）、`memory_mib`（**解除 `external_workload.py` 第 36 行写死的 `8192`**，改为配置文件驱动，支持 `2048` / `4096` / `8192` 并在实验报告中强制记录）
     - `branch_type`（严格区分 `divergent_sampled`、`same_path_fanout`、`setup_prefix_grpo`，杜绝口径混淆）
     - `setup_checkpoint_step`（针对增量型任务标明“环境/数据准备完成点”，供 Mode 1b `setup-prefix-grpo` 使用）
     - `incremental_layer_profile`（声明运行期预期新增共享目录/文件，如 JDK/Maven、safetensors 权重、预处理数据集）
     - `validator`（确定性退出码 + 输出/补丁/哈希校验钩子）。

2. **收敛已有 8 个任务到统一 Registry（兼容原有单脚本）**：
   - 已有 3 个异构分支 SWE：`pydata__xarray-6992`、`prettier__prettier-6604`、`sphinx-doc__sphinx-7590`；
   - 已有 5 个外部任务（复用 `external_workload.py`）：`large-scale-text-editing`、`reshard-c4-data`、`build-cython-ext`、`django__django-16819`、`matplotlib__matplotlib-24177`。

3. **新增 3 个高区分度运行期增量任务的适配与离线验证框架**（参照 `c4_schedule_inputs.py` / `external_workload.py` 风格）：
   - **`apache__logging-log4j2`**（EnvBench JVM，`setup_checkpoint_step` 设在 Java 17 安装与 Maven 依赖拉取完成处，随后分叉多路编译/测试）；
   - **`hf-model-inference`**（Terminal-Bench 2.1，`setup_checkpoint_step` 设在 `255 MiB` `model.safetensors` 本地落盘处，随后分叉多路 `mmap` 加载权重并启动推理请求校验；支持本地离线权重 HTTP/镜像源映射，去除硬编码 IP/PID）；
   - **`train-fasttext`**（Terminal-Bench 2.1，`setup_checkpoint_step` 设在 Yelp Parquet 预处理完成处，随后分叉多组超参训练并校验模型体积 `< 150 MB` 与准确率）；
   - **配套预 Profiling 脚本 `scripts/profile_workload.py`**：一键在单沙箱上跑通单个新任务并输出 `profile.json`（总物理 PFN、文件缓存、匿名堆占比、运行期新写入且被后续步骤重读的字节量、退出码一致性），作为纳入主矩阵的自动化门禁。

### 验收标准
- 新增 `tests/test_workload_registry.py`（校验全部任务 schema 合法性、内存档位覆盖、新任务 validator 离线单测）；
- 现有 `test_external_workload.py`、`test_c4_density_input.py`、`test_text_editing_schedule.py`、`test_cython_schedule.py` 全部保持 PASS。

---

## Milestone 4（P1）：通用 DAG/Tree Rollout 引擎与确定性 Think-Time 注入器

### 目标
用统一的 `scripts/rollout_engine.py` 替代分散的静态调度逻辑，完整、真实地支持 [docs/evaluation/archive/planning/evaluation-guide.md](../../../../docs/evaluation/archive/planning/evaluation-guide.md#4-完整且真实的-rollout-方式设计) 中的 **5 种 RL Rollout 模式** 与 **确定性 LLM Think-Time 注入**。

### 具体改造清单

1. **确定性 Think-Time 注入器 `scripts/think_time.py`**：
   - 将现有 `PAGE_CACHE_CONTROL_SUMMARY.md` 中的固定 4 秒段间空窗泛化为可配置策略：
     - `none`（0 s，纯工具速度对照）
     - `fixed:<seconds>`（如 `fixed:4.0`，与历史实验兼容）
     - `lognormal:median=<s1>,sigma=<s2>,seed=<int>`（模拟真实 2–15 s LLM 推理等待，相同种子在所有 Baseline 上生成**完全一致的每步等待序列**）
     - `trace_recorded`（直接回放原始轨迹记录的每步 LLM API 响应耗时）；
   - 在账本中严格分离 `tool_wall_ns`、`think_time_ns`、`lifecycle_ns`（start/snapshot/fork）与 `monitor_pause_ns`，防止 Think-Time 污染纯工具执行指标。

2. **通用调度引擎 `scripts/rollout_engine.py`（支持 5 种模式）**：
   - **`cold-grpo`（Mode 1a）**：$G$ 个独立沙箱从基础镜像并行冷启并完整执行；
   - **`setup-prefix-grpo`（Mode 1b）**：单沙箱执行至 `setup_checkpoint_step` → 执行 1 次 Checkpoint → 并行 fork 出 $G$ 个子沙箱执行剩余后缀（支持各子沙箱注入不同参数/变体，如不同超参或测试子集）；
   - **`bpo-tree`（Mode 2）**：读取通用树形/DAG 描述（支持深度 2–4、任意扇出 $K$ 与非对称二级分叉）；新增 `--retire-on-finish`（默认开启：子分支执行完成立即记录终态并销毁回收，还原真实并发水位而非强行保活全部叶节点）；
   - **`online-tvcache`（Mode 3）**：实现真实的异步动态 **Tool Call Graph (TCG)** 控制器：
     - 支持按确定性错峰到达时间表（arrival schedule）提交轨迹流；
     - 运行最长公共前缀匹配（LPM）：命中步骤直接返回缓存工具输出（0 沙箱执行），分歧点从最近可用快照恢复，同步保存 checkpoint 并异步 fork；
     - 支持有界快照池上限 `--tcg-max-snapshots=M` 与 **LRU 驱逐策略**（驱逐时真正调用快照删除 API，在线激发 IDAX `NativeBlockGC` 与 Selective Compaction）；
   - **`mcts-beam`（Mode 4）**：支持深度 $D = 6..12$ 代、Beam Width $B = 2..4$ 的树搜索循环：每代 expand $K$ 个子节点 → 执行步段并打分（读取确定性分数表）→ 剪枝销毁低分分支 → 保留 Top-$B$ 封层进入下一代，并按确定性配置在第 $g$ 代执行祖先回溯（自然构造“老兄弟与新分支热页共存”）；
   - **`cluster-mix`（Mode 5）**：多任务混部调度器，按确定性队列并发混跑多个不同任务的 Rollout Group（配合 `ThinkTimeInjector` 用于饱和密度与吞吐压测）。

### 验收标准
- 新增 `tests/test_think_time.py`（验证同 seed 跨后端序列逐毫秒一致、时间账本严格加和）；
- 新增 `tests/test_rollout_engine.py`（用内存 mock backend 跑通全部 6 种模式，断言精确的 `create / exec / snapshot / fork / delete` 调用次数、LRU 驱逐触发、提前回收顺序与 MCTS 回溯祖先引用正确性）。

---

## Milestone 5（P1）：多维实验矩阵、内存墙饱和密度压测与敏感性/隔离套件

### 目标
补齐当前 Evaluation 最缺的三块论文重磅实验：**多维交替矩阵**、**固定物理内存墙饱和密度压测**、以及 **参数敏感性 / KSM 收敛曲线 / 兄弟性能隔离**。

### 具体改造清单

1. **统一矩阵运行器 `scripts/run_evaluation_matrix.py`**：
   - 继承 `run_django_schedule_matrix.py` 的核心优点：严格交替反序（消除热身与磁盘漂移）、每组前清宿主页缓存、锁频/KSM 状态自动保存与 `finally` 恢复、磁盘容量守卫、以及断点续跑（`--resume`）；
   - 支持灵活指定：`--backends`、`--workloads`、`--rollouts`、`--rounds`（默认 3，可设 5）、`--think-time`、`--monitor-profile`；
   - 自动汇总每组的中位数（Median）、IQR、`[min, max]` 与 $p_{50}/p_{95}/p_{99}$。

2. **升级 `scripts/host_density.py` 支持内存墙饱和压测**：
   - 解除当前仅允许 `prettier6604` / `c4` 与 `COUNTS=(1,2,4,7,10)` 的硬限制，支持任意已注册任务与多任务混部 `cluster-mix`，并发序列支持自定义（如 `1,4,8,16,24,32,48`）；
   - 新增 `--memory-cap-gib` 参数：为整个实验根 cgroup 设置 `memory.max`（并可选禁用 swap `memory.swap.max=0`），自动递增并发数直至触发 OOM 事件（`memory.events:oom_kill > 0`）或 $p_{99}$ 工具延迟超过预设 SLA 门槛；
   - 输出核心系统级指标：`max_oom_free_concurrency`、`rollout_throughput_per_hour`、`marginal_pfn_mib_per_vm` 与 `p99_tool_latency_s`。

3. **新增专项评估套件 `scripts/run_sensitivity_and_isolation.py`**：
   - **子实验 A（RASK 风格参数敏感性扫描）**：自动遍历并记录每档指标：
     - `IDAX_SHORT_READ_MAX`: `65536, 262144, 524288, 2097152`
     - `IDAX_COMPACT_MIN_LIVENESS`: `0.15, 0.30, 0.50, 0.70`
     - `IDAX_COMPACT_MAX_SOURCES`: `4, 8, 16, 24, 64`
     - `IDAX_RESTORE_PREFAULT_BYTES`: `0, 65536, 131072, 1048576, 16777216`
   - **子实验 B（KSM 收敛时间剖面）**：在 `overlaybd-ksm`（default / aggressive）与 `idax-full` 上，注入 Think-Time 并在 `t = 0..120 s` 以 1 s 粒度输出 `memory.current`、`ksmd` CPU% 与 KSM `/sys/kernel/mm/ksm/pages_sharing`；
   - **子实验 C（AgileLog 风格兄弟性能隔离）**：8 并发同源子沙箱中指定 1–2 个“噪点兄弟（Noisy Sibling）”执行高强度覆写/编译压力，测量其余正常兄弟沙箱的工具延迟 CDF（$p_{50}/p_{95}/p_{99}$）。

### 验收标准
- 新增 `tests/test_evaluation_matrix.py`、`tests/test_density_cap.py`、`tests/test_sensitivity_suite.py`（全部离线 mock 验证顺序反序、续跑逻辑、内存墙解析与结果 schema）；
- 全部单测通过。

---

## Milestone 6（P2）：论文结果聚合、反踩坑自动审计与图表导出

### 目标
将所有实验结果一键转化为论文级 CSV、Markdown 摘要与矢量图（SVG/PDF），并内置自动化审稿红线审计，杜绝口径错漏。

### 具体改造清单

1. **新增 `scripts/export_paper_artifacts.py`**：
   - 扫描指定结果根目录，生成对应 [docs/evaluation/archive/planning/evaluation-guide.md](../../../../docs/evaluation/archive/planning/evaluation-guide.md#6-论文图表规划总表一图一论点) 的全部数据表与图表（`fig1_macro_memory`、`fig2_macro_latency_cpu`、`fig3_rollout_modes`、`fig4_density_pareto`、`fig5_multigen_compaction`、`fig6_ablation`、`fig7_ksm_isolation`、`fig8_sensitivity`）；
   - 保留完整原始数据在忽略目录中，导出用于归档的精简汇总 JSON/CSV（单文件严格 `< 1 MiB`）。

2. **内置 6 项审稿公平性自动门禁（`--audit`）**：
   - 检查同组对比的 `guest_kernel_release` 完全一致；
   - 检查 `O_DIRECT` 与 `durable FLUSH` 标志一致；
   - 检查所有记录均含完整的 `host_total_cpu`（含 `ksmd` / `broker` / 存储后端）；
   - 检查多代实验同时分列 `idax_native_body_pfn_bytes` 与 `ram_snapshot_backing_pfn_bytes`；
   - 检查 KSM / DAMON 对比均记录了真实 `think_time` 参数而非零空窗；
   - 检查实验后零残留（进程、`ublk`、来源 FD、非预期新增 VM）且原始失败样本未被静默剔除。

### 验收标准
- 新增 `tests/test_paper_export_audit.py`（构造合成完整结果集 + 刻意注入违反红线的坏样本，验证导出成功且审计能精准捕获每一项违规）；
- 全量离线门禁 `bash scripts/check-platform-offline.sh` 与 `unittest discover` 100% PASS。

---

## 2. 给 Codex 的推荐分步执行指令顺序

建议按以下顺序分批交给 Codex（每完成一个 Milestone 先跑全量离线测试再提交一个干净 commit）：

1. **Batch 1（核心打通）**：执行 **Milestone 1 + Milestone 2**（最先打通 `6.19.9` 能力探测、`CgroupDirectBinding`、5 类 Backend Profile 和 IDAX 并行 PFN 观测；同步在 `IDAX_sandbox` 补齐 `IDAX_INCREMENTAL_SEAL=off`）。
2. **人工检查点（并行或穿插执行）**：人工按 [KERNEL_UPGRADE_RUNBOOK.md](./KERNEL_UPGRADE_RUNBOOK.md) 完成宿主机 `6.19.9` 核验/更换与开启 DAMON 的统一 Guest `6.19.9` `vmlinux` 构建，并用 Batch 1 在实机上跑通 1 轮 `xarray-6992` 的 `overlaybd-preserve` / `overlaybd-damon` / `idax-static-base` / `idax-full` 端到端冒烟。
3. **Batch 2（Workload 与 Rollout 扩展）**：执行 **Milestone 3 + Milestone 4**（接入 `workload_registry`、3 个运行期增量任务、`rollout_engine.py` 5 种模式与 `think_time.py`）。
4. **Batch 3（压测矩阵与论文自动化）**：执行 **Milestone 5 + Milestone 6**（多维交替矩阵、内存墙饱和密度、敏感性/KSM/隔离套件与论文图表审计导出）。
