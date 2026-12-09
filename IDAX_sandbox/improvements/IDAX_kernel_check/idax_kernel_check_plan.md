# IDAX_kernel_check 阶段计划：新内核 Census 绑定、实机冒烟验收与子仓库合一提交（Codex 执行规范）

> **阶段定位**：在物理机宿主机（`6.19.9-idax-asb-host`）与统一 Guest 内核（`6.19.9-idax-asb-guest`）已完成切换、`evaluation/AgentSandboxBench` 已交付 M1–M6 离线平台的基础上，本阶段完成进入大规模论文实验前的**最后一道实机就绪闭环**，并将所有干净代码（含转为子目录的 `evaluation/AgentSandboxBench`）提交并推送至主仓库当前分支 **`sandbox`**。
>
> **工作目录**：主仓库根 `/home/shao/IncrementalDAX`（当前分支 `sandbox`）；本阶段精简结果与最终报告统一落盘至 `IDAX_sandbox/improvements/IDAX_kernel_check/experiment/`（原始运行日志与临时文件仅放被忽略的 `.artifacts/` 或 `runs/`，绝不进入 Git）。

---

## 0. 执行红线（Codex 必须严格遵守）

1. **禁止修改内核、GRUB 或重启物理机**：宿主机已稳定运行 `6.19.9-idax-asb-host`，Guest 已就绪 `6.19.9-idax-asb-guest`，本阶段不重装内核。
2. **实机问题就地闭环修复**：若实机冒烟暴露真实 Bug（代码逻辑、权限、配置、编译产物、观测口径或清理残留），必须查明根因、修复并补充离线回归测试后重跑至 100% PASS；**禁止跳过断言、降低校验门禁或隐藏失败记录**。
3. **禁止提交任何大文件、脏数据与子模块脏改**：
   - 任何入库文件必须 `< 1 MiB`；严禁提交 `.artifacts/`、`runs/`、`raw/`、`build/`、`target/`、`vendor/`、`runtime/`、内核镜像（`vmlinux`/`bzImage`）、磁盘镜像、`.log`/`.tar`/`.pyc`/`.pdf`/`.pptx` 及凭据文件；
   - **禁止使用 `git add -A` 或 `git add .`**：工作区存在子模块 `baselines/AgentENV`（`m`）与 `baselines/TrEnv-X`（`?`），严禁误提交子模块脏改动！必须按路径显式 `git add`；
   - 必须通过 `python3 idaxfs/scripts/check_git_contents.py --index`（`violations == 0`）后方可 commit。
4. **移除 `evaluation/AgentSandboxBench/.git` 前必须先固化溯源记录**：确保先记录原 HEAD hash 与关键提交历史，删除 `.git` 后再由主仓库按普通子目录纳管（确认暂存区零 `160000` gitlink）。

---

## 任务 1：`guest_census_helper` 与新 Guest 内核（`6.19.9-idax-asb-guest`）精确绑定与实机校验

### 背景与核验目标
`evaluation/AgentSandboxBench/scripts/evaluation_runtime.py`（第 273–277 行）要求开启 Guest 文件缓存普查时，上传的 `guest_census_helper`（基于 `idaxfs/benchmarks/support/agent_cache.py`）必须与当前 Guest 内核 `6.19.9-idax-asb-guest`（`IDAX_sandbox/build/kernel-asb-guest/vmlinux`，SHA256 `125992f97999997b6140ec60b073c6badbea490c85137be684c50dd566c36f53`）做**精确结构体偏移校验与哈希绑定**（`guest_census_kernel_sha256`）。
因为新 Guest 内核开启了 `CONFIG_DAMON=y` 等配置，**不能直接假设旧 `6.19.9-idax-firecracker` 的偏移一定不变**，必须用真实构建配置做编译期/DWARF 证明 + 实机 Guest 校验。

### 执行步骤

1. **直接复用既有 `IDAX_sandbox/src/measure/layout.c` + `check-layout.sh` 做编译期精确验证（几秒完成）**：
   - 仓库已有 10 行编译期校验文件 `IDAX_sandbox/src/measure/layout.c`（内置 4 条 `static_assert`：`sizeof(struct page) == 64`、`offsetof(struct page, mapping) == 24`、`offsetof(struct address_space, host) == 0`、`offsetof(struct inode, i_mode) == 0`）和 9 行脚本 `IDAX_sandbox/scripts/check-layout.sh`；
   - 只需将 `O=` 指向新 Guest 内核构建目录 `IDAX_sandbox/build/kernel-asb-guest`（独立 `M=` 输出至 `build/layout-asb-guest`，不覆盖原 `results/measurement-layout.json`）执行：
     ```bash
     make -s -C IDAX_sandbox/vendor/linux O="$PWD/IDAX_sandbox/build/kernel-asb-guest" M="$PWD/IDAX_sandbox/build/layout-asb-guest" layout.o
     ```
   - 同步核对 `CONFIG_PROC_KCORE=y`、`CONFIG_PROC_PAGE_MONITOR=y`、`CONFIG_KALLSYMS=y` 及 `nm IDAX_sandbox/build/kernel-asb-guest/vmlinux | grep ' vmemmap_base$'`；
   - **若 4 条 `static_assert` 全部编译通过**：即已数学证明新内核偏移未变，直接复用现有 `agent_cache.py` 即可（仅需核对 `evaluation_runtime.py` 调用 `/opt/asb-input/agent_cache.py` 的 CLI 参数与 JSON 字段契约是否 100% 匹配）；若有任何一条 `static_assert` 失败，则据实测偏移适配 helper。

2. **固化精确绑定记录（Attestation）**：
   - 将本次编译证明结果写入 `IDAX_sandbox/improvements/IDAX_kernel_check/experiment/guest-census-attestation.json`（记录 `kernelrelease`、`vmlinux_sha256`、`config_sha256`、`helper_path`、`helper_sha256`、4 项 `static_assert` 结果，`< 5 KiB`）；
   - 更新 `evaluation/AgentSandboxBench/configs/kernel-profile.json`（同步确认不破坏既有 schema 单测），记录已验证的 `guest_census_helper` 路径与 `guest_census_kernel_sha256`（与 `sha256` 严格一致）。

3. **在真实 `6.19.9-idax-asb-guest` VM 内做 1 次实机普查核对**：
   - 可直接结合任务 3 的 Smoke 1 一起完成（或在单 VM 里写一个 `4 MiB` 文件并运行 `/opt/asb-input/agent_cache.py`），验证无报错且能正确输出非零 `regular` 普通文件缓存页（覆盖 `>= 1024` 页），从而在 `calibrated` 模式下产出非 `null` 的 `file_cache_pfn_bytes`。

---

## 任务 2：新版 `IDAX_sandbox` 全量编译与单元测试门禁

### 目标
将当前工作区尚未编入二进制的新改动（含 `IDAX_INCREMENTAL_SEAL=off` 的 `static_upper.rs`、`broker.rs` / `broker_capture.rs` / `broker_io.rs` / `idax.rs` / `storage.patch` / `apply-agentenv.py`）正式同步到 `vendor/` 并编译发布版二进制，验证构建幂等性与全套单测。

### 执行步骤

```bash
set -euo pipefail
cd /home/shao/IncrementalDAX

# 1. 验证 apply 脚本幂等并同步源码至 vendor/
python3 -B IDAX_sandbox/scripts/apply-storage.py
python3 -B IDAX_sandbox/scripts/apply-agentenv.py
python3 -B IDAX_sandbox/scripts/apply-storage.py
python3 -B IDAX_sandbox/scripts/apply-agentenv.py

# 2. 编译 Rust 产物（idax-native、uvm-ublk-daemon 等 + AgentENV server）
source IDAX_sandbox/scripts/env.sh
cargo build --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
cargo build --release --locked --offline --manifest-path IDAX_sandbox/vendor/agentenv/Cargo.toml -p agentenv --bin server

# 3. 核验核心二进制时间戳与存在性
ls -lh \
  IDAX_sandbox/build/cargo/release/idax-native \
  IDAX_sandbox/build/cargo/release/uvm-ublk-daemon \
  IDAX_sandbox/vendor/agentenv/target/release/server \
  IDAX_sandbox/build/firecracker-target/x86_64-unknown-linux-musl/release/firecracker \
  IDAX_sandbox/build/kernel-asb-guest/vmlinux
```

*(注：确认 `evaluation_runtime.py` 或 `IDAX_sandbox` 查找 `server` 二进制的精确路径——例如是否在 `IDAX_sandbox/build/cargo/release/server` 或 `IDAX_sandbox/vendor/agentenv/target/release/server` 或需要像 `build.sh` 一样拷贝至目标目录，务必核对 `IDAX_sandbox/scripts/build.sh` 并确保路径一致！)*

### 编译后本地单测门禁（全部必须 PASS）

```bash
cd /home/shao/IncrementalDAX
source IDAX_sandbox/scripts/env.sh
cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
python3 -B IDAX_sandbox/tests/fork_compact.py
python3 -B IDAX_sandbox/tests/source_identity.py
```

---

## 任务 3：物理机实机端到端冒烟测试与问题修复

### 目标
在当前物理机（`6.19.9-idax-asb-host`）上，通过 `evaluation/AgentSandboxBench` 的统一入口 `bash scripts/use-platform.sh`，用**已有冻结任务（优先 `pydata__xarray-6992`，如本地 registry 未启动则按 `IDAX_sandbox/scripts/prepare-registry.sh` 启动并记录镜像 `@sha256:` manifest digest）**跑通真实端到端冒烟，确认**整条实验链路 100% 可用**。

### 3.1 准备临时实机 `target.json` 与 `inputs-map.json`（放在 `.artifacts/kernel-check/`，不污染冻结配置）
- `target.json` 必须配置：
  - `idax_root`: `/home/shao/IncrementalDAX/IDAX_sandbox`
  - `kernel_profile`: `/home/shao/IncrementalDAX/evaluation/AgentSandboxBench/configs/kernel-profile.json`
  - `guest_census_helper`: 任务 1 校验通过的 `agent_cache.py` 路径
  - `guest_census_kernel_sha256`: `kernel-profile.json` 中的精确 Guest `vmlinux` SHA256
  - `drop_host_caches`: `true`
  - `images`: 为 `pydata__xarray-6992` 配置含 `@sha256:` manifest digest 的本地 registry 镜像映射（校验与 `source_digest` 一致）
  - 锁频配置 `cpu_frequency_settings` 按物理机实测策略填写（或先在冒烟中验证一次锁频设置与 `finally` 自动回读恢复）。

### 3.2 必跑的 4 项实机冒烟（最小规模 1 轮，追求全面覆盖路径而非久跑）

| 冒烟项 | 测试命令 / 覆盖路径 | 核心必须验证的实机信号 |
| :--- | :--- | :--- |
| **Smoke 1：5 后端全覆盖（`cold-grpo`，`--group-size 2`，1 轮，`--monitor-profile calibrated`）** | `use-platform.sh evaluation --execute --workloads pydata__xarray-6992 --backends overlaybd-preserve,overlaybd-damon,overlaybd-ksm,idax-static-base,idax-full --rollouts cold-grpo --group-size 2 --rounds 1 --think-time fixed:2 --monitor-profile calibrated` | ① 5 个后端全部 `PASS` 且退出码/补丁校验一致；<br/>② `overlaybd-damon` 实测 Guest `damon_reclaim.enabled == Y`、`kdamond_pid > 0`，其余 4 后端均为 `N`；<br/>③ `overlaybd-ksm` 实测宿主机 KSM 开启并采集到 `ksmd` CPU，跑完后 `/sys/kernel/mm/ksm/run` 自动恢复原值；<br/>④ `calibrated` 模式下 **`file_cache_pfn_bytes` 非 `null`**（证明任务 1 的 `guest_census_helper` 真实生效！）且记录实际并行 PFN 观测耗时；<br/>⑤ 宿主机总 CPU 账本完整、资源零残留（无遗留 Firecracker / `ublk` / `idax-native` / cgroup）。 |
| **Smoke 2：分支与增量封层核心对照（`bpo-tree` 或最小分叉，`idax-static-base` vs `idax-full` vs `overlaybd-preserve`，1 轮，`--monitor-profile audit`）** | 针对 `pydata__xarray-6992` 跑 1 轮最小分支（如 `early` 1 父 + 2 子或完整 `bpo-tree`），启用 `--monitor-profile audit` | ① `idax-full` 的 `capture-timing.json`、`ram-export.json` 与逐页 `offset→GPA→HVA→Host PFN` 铁证生成且校验通过；<br/>② `idax-static-base` 验证 `IDAX_INCREMENTAL_SEAL=off` 真实生效（基础 slot 0 共享、运行期写入不封层且父子写隔离正确）；<br/>③ `idax-full` 与 `overlaybd-preserve` 最终补丁逐字节一致。 |
| **Smoke 3：密度限额与专项通路最小验证** | ① `use-platform.sh density` 跑最小 `--counts 1,2 --memory-cap-gib 16`（1 轮）；<br/>② `use-platform.sh sensitivity --suite sensitivity --parameters IDAX_RESTORE_PREFAULT_BYTES` 跑 2 档最小冒烟（或 `ksm` 短窗冒烟） | 验证 `memory.max` 内存墙、`host_density`、敏感性参数透传及回读逻辑在真实物理机上无权限/路径/解析错误。 |
| **Smoke 4：论文导出与 6 项公平性审计门禁** | `use-platform.sh paper --results <smoke_results_dir> --output .artifacts/kernel-check/paper-smoke --audit` | 验证 `measurements.csv`、`statistics.csv` 与审计报告正常生成，6 项公平性门禁无因平台自身缺陷导致的 `FAIL`（缺失未跑实验正常标 `NO_DATA`）。 |

### 3.3 发现问题即修复的闭环要求
- 冒烟中遇到任何报错（如 cgroup 委派、unix socket 长度、权限、二进制路径、`bpftrace`/`mincore`、Guest `agent_cache.py` 偏移/参数、`Static-DAX` 路径、`monitor_profiles` 异常、清理残留等），必须：
  1. 定位并修复根因；
  2. 为修复点补充离线单元测试；
  3. 重新运行受影响的冒烟项直到 100% PASS；
  4. 将所有踩坑、修复细节和最终实测冒烟摘要（含 PFN、文件缓存、耗时、零残留证据）写入精简报告：
     **`IDAX_sandbox/improvements/IDAX_kernel_check/experiment/report.md`**（单文件 `< 100 KiB`），并把精简摘要 JSON 存放在 `IDAX_sandbox/improvements/IDAX_kernel_check/experiment/smoke-summary.json`（`< 100 KiB`，原始日志留在 `.artifacts/` 不入库）。
- 冒烟完成后记得停止临时启动的本地 Docker registry（若由本轮拉起）或恢复其初始状态，确认宿主机进程、KSM、CPU 频率与磁盘空间全部恢复。

---

## 任务 4：去除 `evaluation/AgentSandboxBench/.git`、全量卫生门禁、提交并推送至 `sandbox`

### 4.1 去除子仓库 `.git` 使其成为主项目普通子目录

1. **删除 `.git` 前先固化溯源信息**（写入 `evaluation/AgentSandboxBench/docs/adapt/PROVENANCE.md`）：
   ```bash
   cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
   # 记录当前 HEAD commit、最近 10 条 commit、已合并的外部工作负载来源 commit (d0987e6) 及备份 tag 信息
   git log --oneline --decorate -n 15
   ```
2. **彻底移除 `evaluation/AgentSandboxBench/.git` 目录**：
   ```bash
   rm -rf /home/shao/IncrementalDAX/evaluation/AgentSandboxBench/.git
   test ! -e /home/shao/IncrementalDAX/evaluation/AgentSandboxBench/.git
   ```
3. **清理 `evaluation/AgentSandboxBench` 内的临时脏数据与构建残余**：
   - 检查并清理 `.artifacts/`（确认 `.gitignore` 已忽略，同时顺手清理无关临时文件，确保不会被误暂存）；
   - 检查是否存在残留的 `__pycache__/`、`*.pyc`、`*.log`、`*.o`、`*.so`、`*.bin`、`*.tar*`、`*.svg`（大文件）、`*.pdf`、`*.pptx` 或临时测试输出；
   - 核对 `evaluation/AgentSandboxBench/scripts/check_repo_hygiene.py` 在 `.git` 移除后是否仍然正常通过（注意：**如果 `check_repo_hygiene.py` 或任何单测内部调用了 `git -C <ASB_ROOT>` 且依赖子仓库自身 `.git`，必须适配为主仓库视角或路径前缀过滤，确保全量离线测试 100% PASS！**）。

### 4.2 更新卫生门禁与 `.gitignore`（防大文件与脏数据入库）

1. 检查主仓库 `.gitignore` 与 `evaluation/AgentSandboxBench/.gitignore`，确保以下路径永久被 Git 忽略：
   - `evaluation/AgentSandboxBench/.artifacts/`
   - `evaluation/AgentSandboxBench/.cache/`
   - `evaluation/AgentSandboxBench/runtime/`
   - `evaluation/AgentSandboxBench/results/`
   - `evaluation/AgentSandboxBench/disk-guard.jsonl`
   - `IDAX_sandbox/improvements/IDAX_kernel_check/experiment/runs/`
2. 检查 `idaxfs/scripts/check_git_contents.py` 是否已覆盖 `evaluation/` 的大文件（`MAX_BLOB = 1 MiB` 全局生效）与常见脏后缀；若有需要可补充排除 `evaluation/AgentSandboxBench/.artifacts/` 等路径的规则，确保仓库长期卫生。
3. **运行全套离线与代码测试门禁**（移除 `.git` 后必须再跑一遍！）：
   ```bash
   cd /home/shao/IncrementalDAX/evaluation/AgentSandboxBench
   bash scripts/check-platform-offline.sh
   python3 -B -m unittest discover -s tests -p 'test_*.py'

   cd /home/shao/IncrementalDAX
   source IDAX_sandbox/scripts/env.sh
   cargo test --release --locked --offline --manifest-path IDAX_sandbox/Cargo.toml
   python3 -B IDAX_sandbox/tests/fork_compact.py
   python3 -B IDAX_sandbox/tests/source_identity.py
   ```

### 4.3 显式暂存、逐项核验、提交并推送到 `sandbox`

1. **确认当前分支为 `sandbox`**（`git -C /home/shao/IncrementalDAX branch --show-current` 必须为 `sandbox`）。
2. **按路径显式 `git add`（严禁 `git add -A`，严禁暂存 `baselines/AgentENV` 与 `baselines/TrEnv-X`）**：
   - `IDAX_sandbox/config/guest-asb.config`（若尚未提交）
   - `IDAX_sandbox/patches/`、`IDAX_sandbox/scripts/`、`IDAX_sandbox/src/`、`IDAX_sandbox/tests/` 下的有效改动
   - `IDAX_sandbox/improvements/README.md` 与 `IDAX_sandbox/improvements/IDAX_kernel_check/`（仅计划文档、验证脚本、精简 `report.md` 与 `< 100 KiB` JSON 摘要）
   - `docs/README.md`、`docs/design/00-story-and-key-ideas.md`、`docs/evaluation/`、`docs/vs-agentenv/`
   - `evaluation/AgentSandboxBench/`（已是普通子目录，受其 `.gitignore` 保护）
   - 若修改了主仓库 `.gitignore` 或 `idaxfs/scripts/check_git_contents.py`，一并显式 `git add`。
3. **提交前强制四重核验（任何一项不通过不得 commit！）**：
   ```bash
   cd /home/shao/IncrementalDAX

   # 核验 1：官方 Git 内容与 1 MiB 门禁（必须 violations == 0）
   python3 idaxfs/scripts/check_git_contents.py --index

   # 核验 2：确认暂存区零 gitlink (160000)（排除已有合法子模块 baselines/）
   git ls-files --stage evaluation/ | awk '$1 == "160000" {print "ERROR_GITLINK:", $0; exit 1}'

   # 核验 3：确认暂存区无 baselines/ 脏修改、无 .artifacts/、无 runs/、无大文件
   git diff --cached --name-only | grep -E "^baselines/|\.artifacts/|/runs/|/raw/|/build/|/target/|/vendor/|\.log$|\.tar|\.ext4$|\.qcow2$|vmlinux$|bzImage$" && { echo "DIRTY_FILES_STAGED"; exit 1; } || echo "CLEAN_STAGE_OK"

   # 核验 4：打印暂存区前 15 大文件大小供人工/日志审计（必须全部 < 1 MiB）
   git diff --cached --name-only -z | xargs -0 stat -c '%s %n' | sort -nr | head -n 15
   ```
4. **提交并推送到远端 `origin/sandbox`**：
   - 建议拆分为 1–2 个语义清晰的 commit（或 1 个完整闭环 commit），并先更新 `IDAX_sandbox/improvements/README.md` 中的 `IDAX_kernel_check` 状态列指向已完成的 `experiment/report.md`；
   - 执行 `git push origin sandbox`；
   - 推送后执行最终验收：
     ```bash
     python3 idaxfs/scripts/check_git_contents.py --rev HEAD
     git status --short
     git log -n 5 --stat
     ```

---

## 最终交付验收清单

- [ ] `guest_census_helper` 已对 `6.19.9-idax-asb-guest` 完成编译期/DWARF 结构体偏移证明与真实 VM 普查验证，并产出 `guest-census-attestation.json`；
- [ ] 新版 `IDAX_sandbox`（含 `Static-DAX` / `IDAX_INCREMENTAL_SEAL=off`）已通过幂等 apply、release 编译与全套 Cargo/Python 单测；
- [ ] 物理机（`6.19.9-idax-asb-host`）上 4 项实机冒烟（5 后端 `cold-grpo`、分支 `audit`、密度/专项最小通路、论文导出审计）全部 PASS，发现的问题均已修复并补齐回归单测；
- [ ] `evaluation/AgentSandboxBench/.git` 已彻底移除且溯源文档已保留，无 `160000` gitlink，移除后 `check-platform-offline.sh` 与全量 `unittest` 仍 100% PASS；
- [ ] `python3 idaxfs/scripts/check_git_contents.py --index` 与 `--rev HEAD` 均 `violations == 0`，无大文件、无脏数据、未误提交 `baselines/` 脏状态；
- [ ] 已提交并成功推送到当前分支 `origin/sandbox`，精简验收报告已写入 `IDAX_sandbox/improvements/IDAX_kernel_check/experiment/report.md`。
