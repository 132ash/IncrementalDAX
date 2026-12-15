# AgentSandboxBench v1 平台交付记录

> 历史平台记录。当前入口见[三任务步骤](../../../README.md)，计时和对照条件以[本轮实测](../../../../docs/evaluation/results/FAIR-RESULTS.md)为准。

> 本文保留 v1 固定任务的实验配置。当前 v2 [采样与回放流程](../../../rollout/README.md)从[任务清单](../../../workloads/tasks/)读取配置，默认保留宿主页缓存、按录制的模型等待回放并启用 `light` 监控。文中的 `configs/workloads/` 已由[兼容适配器](../../scripts/workload_registry.py)取代。

2026-12-09：已实现 [NEXT_EVALUATION_PLATFORM_PLAN.md](NEXT_EVALUATION_PLATFORM_PLAN.md) 的 M1–M6 软件与离线验收。Host/Guest 内核沿用已通过 A.4/A.5 的 [kernel-profile.json](../../configs/kernel-profile.json)。本次没有启动真实实验矩阵、安装内核或修改 GRUB。

实机接口例外：原 Guest 的 short-read 上限是源码中的固定 512 KiB，没有 `IDAX_SHORT_READ_MAX` 对应接口。本次交付 [short-read 参数补丁](../../patches/idax-short-read-max.patch)及 boot 参数映射/回读门禁；该轴需按内核 runbook 重新构建 Guest 并更新 profile/attestation 后才能执行。补丁已做 `git apply --check`，未应用到现用内核、未编译或启动新 Guest。其它三条敏感性轴已接入现有 IDAX 参数。

## 实现范围

| 阶段 | 实现与入口 | 验证范围 |
|---|---|---|
| M1 | `kernel_capabilities.py`、`CgroupDirectBinding`、`backend_profiles.py`；5 个 MicroVM profile、3 个消融；Rust/Python broker 的 `IDAX_INCREMENTAL_SEAL=off` | 内核能力及 fallback、cgroup 归属、参数恢复；Static-DAX flush/copy/restore 及父子写隔离 |
| M2 | 复用 `host_rootfs_layers.py`、`host_backing_pfn_batch.py`、`host_sandbox_monitor.py`；`monitor_profiles.py`、`page_chain_audit.py` | inode/PFN 并集、DAX aperture 跳过、已提交但未恢复的 RAM 层、CPU 分类、探针暂停/恢复顺序、GPA 内存洞与 DAX window 坐标 |
| M3 | `configs/workloads/`、`workload_registry.py`、`incremental_workloads.py`、`profile_workload.py` | 14 项 schema、Tier-1 的 8 项任务、固定输入/资产哈希、输出及测试计数校验、profile 准入拒绝路径 |
| M4 | `rollout_engine.py`、`think_time.py` | 6 种模式的真实生命周期调用、TCG 输出复用/LRU 删除、DAG 依赖/提前回收、MCTS 分数/祖先回溯、混部、异常清理 |
| M5 | `run_evaluation_matrix.py`、扩展 `host_density.py`、`run_sensitivity_and_isolation.py` | 交替反序、续跑与失败保留、内存墙/OOM/SLA、参数分组、KSM 时间序列及正常兄弟延迟 CDF |
| M6 | `export_paper_artifacts.py` | 8 组 CSV/SVG/PDF、统计表、单件 `< 1 MiB`、6 项公平性门禁；缺失实验显示 `NO_DATA` |

统一入口为 `bash scripts/use-platform.sh {evaluation,profile,density,sensitivity,paper}`。所有新实验共用 registry、后端生命周期和监测器。原 `check/run/report` 及冻结 `platform-*.json` 保留原语义。

四个只有转发作用的启动脚本已删除，功能合入原外部矩阵入口：

| 旧脚本 | 当前命令 |
|---|---|
| `run_c4_schedule_matrix.py` | `run_django_schedule_matrix.py --task c4` |
| `run_cython_schedule_matrix.py` | `run_django_schedule_matrix.py --task cython` |
| `run_matplotlib_schedule_matrix.py` | `run_django_schedule_matrix.py --task matplotlib24177` |
| `run_text_editing_schedule_matrix.py` | `run_django_schedule_matrix.py --task text_editing` |

当前卫生门禁统计 `scripts=171`：精简后的 162 个文件，增加 13 个职责明确的公共模块，删除 4 个转发器。原有 3 个显式保留的孤立组件及数量告警继续如实输出，没有放宽门禁。原始运行文件统一放 `.artifacts/`；历史 `IDAX_sandbox/results/`、`improvements/`、`docs/records/` 未改动。

## 运行前准备

执行真实实验需要已构建的 IDAX/AgentENV 可执行文件、KVM/ublk、可委派的 cgroup v2 CPU/memory 控制器，以及 PFN 查询需要的 host 权限、bpftrace、bpftool、libbpf。运行器创建自己的 cgroup、服务目录、凭据和短 Unix socket 路径，不连接或停止现有服务。每个案例持有磁盘写入租约并维持 20 GiB 宿主保留。

镜像拉取与 OverlayBD/native 转换在独立 `asb-prep-*` cgroup 中完成。默认缓存位于 `.artifacts/prepared-caches/<storage_mode>/`，可用 target 的 `image_cache_root` 指定同文件系统目录。每轮硬链接不可变数据和索引，为 JSON 元数据生成私有副本并重建 native catalog 的路径/身份键；不共享可写的 GC 数据库或运行目录。跨文件系统硬链接会失败，需把缓存根移到输出所在文件系统。失败预热保留记录且不复用，成功缓存按镜像、构建产物和内核身份复用。

顺序固定为：关闭预热服务 → 安装本轮缓存链接 → `sync`、`drop_caches=3`、`POSIX_FADV_DONTNEED` 和裸 `mincore` 验证 → 创建被测 cgroup/服务 → 启动前驻留量读回 → 预备 PFN 池 → 监控与 rollout 计时。`image_prewarm_elapsed_ns`、`pfn_pool_prewarm_ns` 独立于 `elapsed_ns`；`pre_run_backing_resident_bytes` 与逐文件的 `pre-run-backing-residency.json` 提供冷态证据。运行后检查共享 inode/版本不变且没有在被测 cgroup 中新建 `base-*`。删除本轮 `service/`、`native-cache/` 只会删除本轮目录项，保留共享预热基底。

Static-DAX 修改位于 IDAX 源码与补丁生成器，更新 vendor/构建产物使用原构建流程：

```bash
cd /home/shao/IncrementalDAX
python3 -B IDAX_sandbox/scripts/apply-storage.py
python3 -B IDAX_sandbox/scripts/apply-agentenv.py
source IDAX_sandbox/scripts/env.sh
cargo build --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
cargo build --release --locked --offline --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server
```

`target.json` 的最小示例（保存在 `.artifacts/inputs/`，不要覆盖冻结配置）：

```json
{
  "idax_root": "/home/shao/IncrementalDAX/IDAX_sandbox",
  "kernel_profile": "/home/shao/IncrementalDAX/evaluation/AgentSandboxBench/configs/kernel-profile.json",
  "cgroup_parent": "/sys/fs/cgroup",
  "drop_host_caches": true,
  "cpu_frequency_settings": {},
  "ksm_policy": "default",
  "images": {}
}
```

`cpu_frequency_settings` 接受明确的 sysfs 文件路径到目标值的映射，例如各 CPU policy 的 `scaling_min_freq`/`scaling_max_freq`。应按实验主机支持的频率填写；空映射表示不锁频。频率与 KSM 设置在 `finally` 中恢复并回读，运行前值保存在 `host-settings-before.json`。输入环境中的 `IDAX_*` 不会意外覆盖后端 profile。可在 target 中提供 `damon_parameters`（如 `min_age`、`quota_ms`），仅应用于 DAMON profile。

运行镜像必须含 `@sha256:` manifest digest。原 registry 中只有 config digest 的本地 Log4j 镜像，需经已有 OCI 验证流程获得 manifest 映射，在 `images[task_id]` 填写 `reference` 和匹配 registry 的 `source_digest`。该映射固定在所有后端上，不能用未验证的重建镜像替代。

`inputs-map.json` 示例：

```json
{
  "pydata__xarray-6992": {
    "inputs": "/home/shao/IncrementalDAX/IDAX_sandbox/build/workload/tasks/xarray-6992/trace"
  },
  "hf-model-inference": {
    "assets": "/absolute/local/hf/assets.json",
    "profile": "/absolute/local/hf-profile/profile.json"
  }
}
```

SWE 输入使用冻结的 `agent-sampling.json`、`rollouts.json`、`segments/*/actions.tsv`，校验原配置中的固定哈希并保留实际异构分支。Prettier 历史同名 inspect 文件复用既有按角色归一化逻辑，从固定 sampling 读取各分支原始命令，不重新采样、不改写源文件。Xarray/Sphinx 保留冻结 PATH 和 unset 环境；backbone 末尾增加源文件/补丁哈希校验。每次运行的 `request.json` 保存实际步骤及归一化记录；混部结果逐任务保留镜像、内存档位、分支类型与输入 digest。

原外部任务的 `inputs` 是既有固定上游结果仓库；继续校验原动作、预期非零退出码、输出标记/测试计数和可用的原始 validator/最终补丁。若回放需要原镜像源映射，可在该输入目录提供 `guest-env.sh`。同路径任务始终标记 `same_path_fanout`。

三个增量适配器仅使用本地 hash-locked 资产：

| 任务 | `assets.json` 的 `files` 键 |
|---|---|
| Log4j2 | `jdk.tar`、`maven.tar`、`maven-repo.tar`、`project.tar` |
| HF 推理 | `wheels.tar`、`requirements.lock`、`model.tar`；另有顶层 `weights_sha256` |
| FastText | `wheels.tar`、`requirements.lock`、`yelp-train.parquet`、`yelp-test.parquet` |

每个文件项为 `{"path":"相对 manifest 的本地路径","sha256":"完整 SHA-256"}`。归档内直接放安装根内容，例如 `jdk.tar` 解出 `bin/java`，`model.tar` 解出 `model.safetensors`、配置和 tokenizer；wheel lock 使用 pip 的 `--require-hashes` 格式。JVM 使用离线 Maven 缓存，HF 禁止 Hub 网络访问，FastText 使用独立的固定测试集。FastText 校验的范围是公开 holdout，不声称通过未运行的私有测试。

## 预分析与主矩阵

新增量任务进入矩阵/密度/专项套件前必须先通过 `profile.json`，任务、镜像、内存档位和输入 digest 都必须一致：

```bash
bash scripts/use-platform.sh profile \
  --workload hf-model-inference --assets .artifacts/inputs/hf/assets.json \
  --target .artifacts/inputs/target.json --output .artifacts/hf-profile
```

预分析需配置 `guest_census_helper` 和 `guest_census_kernel_sha256`，后者必须对应当前 Guest 的精确构建；不能把旧内核结构偏移直接套用到新内核。普通 `calibrated` 运行可以不提供 guest census，此时 `file_cache_pfn_bytes=null`，不会用 Guest Cached 填充。缺少该证据的新任务不能通过 profile 门禁。

重读量通过仅在预分析开启的 `strace` 采集；Guest 未安装时可用 `--strace /absolute/local/static-strace` 上传本地静态可执行文件。该值是“对 setup 创建的热集文件成功执行 read-family syscall 的逻辑字节量”，包括重复读取和验证读取；不含 mmap fault，属于下界，也不等于磁盘流量或唯一驻留量。

默认只生成计划，可先检查规模：

```bash
bash scripts/use-platform.sh evaluation --workloads tier1 \
  --rollouts cold-grpo --output .artifacts/tier1-plan
```

执行与续跑：

```bash
bash scripts/use-platform.sh evaluation --execute \
  --target .artifacts/inputs/target.json --inputs-map .artifacts/inputs/inputs-map.json \
  --workloads pydata__xarray-6992 --rollouts cold-grpo,setup-prefix-grpo,bpo-tree,online-tvcache \
  --rounds 3 --think-time fixed:4 --monitor-profile calibrated \
  --output .artifacts/xarray-matrix
```

重复同一命令加 `--resume` 跳过已成功案例；重跑已失败案例还需 `--retry-failed`，原失败 attempt 始终保留。SIGINT/SIGTERM 会等待自有探针退出并清理资源。若进程被强制杀死，只有存在已验证清理的 `result.json` 才自动恢复状态；未能证明清理的 `RUNNING` attempt 会阻止续跑。

Rollout 参数包括 `--group-size`、`--tcg-max-snapshots`、`--[no-]retire-on-finish`。`setup-prefix-grpo` 必须选有有效 setup checkpoint 的任务；原同路径任务可先使用 cold/tree/TCG。`--rollout-plans` 的格式是 `{workload_id: {mode: plan}}`；plan 可显式指定 `variants`（每支环境参数）、DAG `nodes`、TCG `trajectories` 及其 `arrival_ns`。MCTS 必须提供完整确定性 `scores` 表（键为 `g<代>.<父序号>.<子序号>`）、`generation_steps`，以及可选 `backtrack`；缺失或非有限分数会失败，不生成假分数。混部的 workload key 使用命令中任务 ID 的逗号拼接顺序。

`trace_recorded` 只适用于确实带有每步 `llm_response_ns` 的计划；`lognormal:median=4,sigma=0.5,seed=17` 在相同逻辑步骤上跨后端逐毫秒一致。Guest 工具时间、think time、生命周期及监测暂停单独记录。并发操作时间的加和不是 makespan。

## 密度、专项评估及导出

```bash
bash scripts/use-platform.sh density --workloads pydata__xarray-6992 \
  --backend idax-full --counts 1,4,8,16,24,32,48 --memory-cap-gib 64 \
  --p99-sla-seconds 30 --target .artifacts/inputs/target.json \
  --inputs-map .artifacts/inputs/inputs-map.json --output .artifacts/density

bash scripts/use-platform.sh sensitivity --suite sensitivity \
  --workload hf-model-inference --assets .artifacts/inputs/hf/assets.json \
  --profile .artifacts/hf-profile/profile.json --target .artifacts/inputs/target.json \
  --output .artifacts/sensitivity

bash scripts/use-platform.sh paper --results .artifacts/accepted-campaign \
  --output .artifacts/paper-export --audit
```

专项入口还支持 `--suite ksm`（default/aggressive/IDAX，0–120 秒曲线）和 `--suite isolation --noise-plan ...`（8 支中 0/1/2 个噪点兄弟）。噪点计划是明确有时限的工具步骤列表；系统不会自行填入无限压力命令。密度只报告实际候选点，未触发 OOM/SLA 时标记下界，不外推最大密度。

使用现用 Guest 时，可先指定 `--parameters IDAX_COMPACT_MIN_LIVENESS,IDAX_COMPACT_MAX_SOURCES,IDAX_RESTORE_PREFAULT_BYTES`。短读轴在各档统一显式开启 `native_cache.short_read=1`，再改变 `short_read_max`；其它轴沿用 full profile 默认行为。短读补丁从主仓库根目录 `git apply evaluation/AgentSandboxBench/patches/idax-short-read-max.patch` 应用到 `idaxfs/linux/idax/` 后，再按 runbook 构建 Guest；不能仅设置环境变量就声称完成该扫描。

`light` 零 VM 暂停；`calibrated` 在 setup/fork/all_done、GRPO 的 `before_final_retire` 及 MCTS 各代边界观测；`audit` 增加捕获/GC 文件及逐页证据。默认 calibrated/audit 的 cold-grpo 保留整组已完成 VM 至 `before_final_retire`，之后统一回收，`all_done` 记录空集 0。结果以 `terminal_sample_policy=completed_cold_group_before_retire` 明示这一口径；它会延长先完成分支的驻留时间。light 仍按完成顺序回收；`--no-retire-on-finish` 则保留至 `all_done`。其它模式保持各自的分支回收策略。

每个 `CommandBackend` 只编译一次 8 worker 探针池，保留程序/映射及 syscall tracepoint 的 FD，服务结束时统一释放。当前内核禁用 perf event 仍有 kprobe 插桩开销，因此 filemap kprobe 仅在非空驻留区间查询时挂载，恢复 VM 后卸下，后续里程碑复用已编译程序。裸 `mincore(PROT_NONE)` 不读取内容，先跳过冷页、按 ≤256 页间距合并驻留区间，再按最多 65,536 页分块进入共享任务队列。全部状态用 NumPy 解码；JSON 摘要在恢复后写入，`.bin` 仅 audit 在恢复后写入。

每个 worker 的私有 BPF 结果表在撤销查询上下文后用 `lookup_and_delete_batch` 读出 NumPy 列并清空，避免小区间反复扫描上一大块残留的条目；保留 token 与完整返回检查。文件 FD 只在本次暂停内复用，所有查询完成后、恢复 VM 前释放，不把 observer 句柄留给后续 GC。

探针 READY、配置清单与 Guest 映射准备好后，并发执行各 Guest census，完成即进入暂停流程。结果记录 `preparation_ns`、`monitor_pause_ns`、`calibration_ns`、`census_done_ns`、`census_to_pause_ns`、`live_vm_count`、`within_one_second`，逐文件记录驻留/查询/跳过页数。早期内核验收记录可按[改进记录](../../../../IDAX_sandbox/improvements/README.md)查阅；大文件全热或大并发仍应依据各次实测判断预算。

逐页审计默认检查 `/usr/bin/python3` 的前 64 个完整页，可在 target 的 `page_audit_paths[task_id]` 与 `page_audit_pages` 中指定实际热集文件和上限。它读取选定文件页，逐页比较前 16 字节并验证 offset→GPA→HVA→Host PFN；DAX source 元组与普通 RAM 分开记录。该模式会扰动缓存，仅用于证据校验。

PFN 是明确里程碑上的并集，不是未采样时刻的物理峰值。100 ms cgroup 曲线单独保留逻辑峰值与积分；native body、native index 与 RAM ancestor backing 分列。宿主总 CPU 包含 cgroup 总账及启用 KSM 时的全局 ksmd；分进程采样没捕获到的退出尾部记入 `unattributed_cgroup_usec`，不从总 CPU 中丢弃。

导出包含原始 attempt 对应的 `measurements.csv`、分组统计 `statistics.csv`、审计表和 8 组图表。Median/IQR/min/max/p50/p95/p99 不混合不同敏感性参数或 KSM 策略。失败与缺失数据可见；审计 PASS 表示公平性检查通过，不代表所有实验都成功或所有图都有实测点。

统计同时按 `terminal_sample_policy` 分组，区分整组终态采样和旧版提前回收。启动前失败以 `execution_stage=not_started` 保留在 CSV 和失败总数中，继续检查零残留，但不虚构 Guest 内核或 CPU 观测；只有启动前失败、没有任何实际测量时审计仍失败。不同矩阵的相同 `case_id` 按来源分别计数。

## 验收记录

执行并通过：

- `bash scripts/check-platform-offline.sh`（包含卫生门禁与 283 项离线用例）；
- `python3 -B -m unittest discover -s tests -p 'test_*.py'`；
- `cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml`（39 项，含真实私有 upper 写入/flush/恢复测试）；
- AgentENV server 的 `cargo check --release --locked --offline`；
- `python3 -B IDAX_sandbox/tests/fork_compact.py`（7 项）；
- 本地 Xarray/Prettier/Sphinx 冻结轨迹输入准备及 cold/setup/tree/TCG 计划检查：各保留 7 个分支，backbone 含新增最终校验分别为 36/30/36 步；没有执行 Guest 命令；
- Tier-1 × 5 后端 × cold/tree/TCG/mix × 3 轮的计划生成：375 个案例，`NOT_EXECUTED`。

离线验证不能替代实机吞吐、饱和密度、PFN 暂停预算和完整工作负载验收。当前交付的是计划要求的软件平台和测试，不新增任何声称已实测的论文结论。
