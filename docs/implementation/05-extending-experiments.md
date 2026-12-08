# 05. 实验复现与新实验接入指南（Reproducing & Extending Experiments）

> **一句话理解本章**：为了方便团队成员**一键复现论文结果**，并快速在现有基础设施上**接入全新的实验脚本、新代码仓库工作负载或新消融开关**，本章先给出全部既有实验的复现命令，再逐步演示如何基于 `benchmark.py` / `common.py` / `core_agent_suite.py` 扩展新实验。

---

## 1. 一键复现已有全部实验

### 1.1 复现 Firecracker 论文评估（E1–E4，40 组）
确保已完成 [03. 构建指南](03-build-and-environment.md#31-首次全量构建与本地-registry--工作负载准备) 中的 `build.sh`、`prepare-registry.sh` 和 `paper_eval/prepare.py`：

```bash
# 从仓库根目录执行（不要同时启动两个实例）
python3 IDAX_sandbox/scripts/paper_eval/run.py                 # 串行跑完 E1 → E2 → E3 → E4（自动跳过已 PASS 的单元）
python3 IDAX_sandbox/scripts/paper_eval/run.py --only E1       # 仅跑某一阶段：E1 | E2 | E3 | E4（加 --force 强制重跑）

# 生成论文报告、汇总 CSV 与 5 张矢量图 (e1/e1-costs/e2/e3/e4.svg)
python3 IDAX_sandbox/scripts/paper_eval/report.py

# 停止本地 registry 并执行最终验收（含 1 MiB / 清理 / 覆盖核对）
docker stop idax-m1-registry
python3 IDAX_sandbox/scripts/paper_eval/validate.py
```

### 1.1b 复现 `fork_compact` 闭环优化评估（F1–F4 与密度对照）
所有 cell 必须串行运行（每次使用独立输出目录），完整脚本索引见 [fork_compact/experiment/README.md](../../IDAX_sandbox/improvements/fork_compact/experiment/README.md)：

```bash
# 示例：运行 F1（Xarray / Sphinx / Prettier / 独立 late）、F2（12 代收敛）、F3（Selective vs Full-Suffix）、F4（预算 4）
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/f1-xarray \
  --test-script improvements/fork_compact/experiment/scripts/f1_xarray.py

# 其余脚本依次替换 --test-script：f1_sphinx.py | f1_prettier.py | late.py | f2.py | f3.py | f4.py | handoff_workloads.py

# 精简 >1 MiB 的大报告（保留完整原件在被忽略的 runs/ 中），汇总 CSV/SVG、核对 PFN 并验收
sudo -n python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/artifacts.py f2-final f3 f4-final
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/analyze.py
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/export_evidence.py
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/validate.py
```

### 1.1c 复现 `rust_broker` 与 VSOCK 共享预算矩阵（B1–B3 / B1-vsock）
完整说明与开关默认值见 [rust_broker/experiment/README.md](../../IDAX_sandbox/improvements/rust_broker/experiment/README.md)：

```bash
# B2（合并启动 A/B）与 B1/B3（OverlayBD vs Python Broker vs Rust Broker）
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/run_matrix.py b2 --suffix=-new
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/run_matrix.py \
  --combined on b1-xarray b1-sphinx b1-prettier b1-late b3-generations b3-selective --suffix=-new

# 精简大 JSON、汇总 CSV/SVG 与检查构建/幂等/1 MiB 门禁
sudo -n python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/analyze.py --compact
python3 IDAX_sandbox/improvements/rust_broker/experiment/scripts/checks.py
```

### 1.2 复现独立 `idaxfs/` Round 3 Canary 与 18 场景矩阵
```bash
cd idaxfs && source env.sh

# 复现 Round 3 三组 Canary（7 轨迹，每侧 2 轮交替；--implementation 改为 build/idax-round3/baseline 可复现 Round 2）
/usr/bin/python3 performance/scripts/core_agent_suite.py \
  --output results/reproduce-round3/xarray \
  --implementation build/idax-round3/scoped \
  --counts 7 --tasks xarray-6992 --strategies bpo grpo --pairs 2

/usr/bin/python3 performance/scripts/core_agent_suite.py \
  --output results/reproduce-round3/sphinx \
  --implementation build/idax-round3/scoped \
  --counts 7 --tasks sphinx-7590 --strategies grpo --pairs 2

# 重建汇总 CSV、图表与性能文档
/usr/bin/python3 performance/scripts/core_agent_report.py \
  --root results/performance/20261202-agent-comparison --round3-root results/idax-round3
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

### 1.3 复现动机实验（`moti/`）
统一入口脚本位于 [moti/experiments/run.sh](../../moti/experiments/run.sh)，支持 `--dry-run` 预检实际调度路径：
```bash
bash moti/experiments/run.sh --dry-run agentenv prettier-6604-rl-fork bpo
bash moti/experiments/run.sh agentenv prettier-6604-rl-fork grpo
```

---

## 2. 在 `IDAX_sandbox/` 中接入一个全新实验（手把手教程）

`IDAX_sandbox/` 已经将“物理机 CPU 锁频/关 KSM → 启动隔离 L1 嵌套宿主机 → 自动传出结果并恢复物理机状态”完全封装在 `scripts/benchmark.py` 与 `scripts/lab.py` 中。**你只需编写一个运行在 L1 内部的 Python 实验脚本**，即可直接复用全部生命周期控制、PFN 采样、内存积分、时间线埋点与零残留检查！

### 2.1 执行链路一览
```text
[物理机] benchmark.py --output-dir <OUT> --test-script <REL_PATH>
   ├─ 锁定 Socket 0 物理核 2 GHz、关闭 KSM（finally 中保证恢复）
   ├─ 调用 lab.py --phase p4 启动 24 GiB / 16 vCPU L1 嵌套宿主机
   │     └─ 将 IDAX_sandbox/ 挂载到 L1 内的 /mnt/IDAX_sandbox
   │     └─ 在 L1 内运行 /mnt/IDAX_sandbox/<REL_PATH>
   │           └─ 你的实验脚本输出 JSON 摘要到 /mnt/IDAX_sandbox/results/p4.json
   └─ 自动回收外层 VM 与临时盘，将 raw runs 与 p4-lab.json 拷贝至 <OUT>/
```
*(若只需轻量功能验证而无需锁频，可直接调用 `sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 --output-dir <OUT> --test-script <REL_PATH>`，使用 8 GiB / 8 vCPU L1。)*

### 2.2 可直接复用的核心实验 API
在 L1 脚本中将 `/mnt/IDAX_sandbox/scripts`、`/mnt/IDAX_sandbox/scripts/paper_eval` 与 `/mnt/IDAX_sandbox/tests` 加入 `sys.path` 后，可直接调用：

| 模块 | 核心函数 / 类 | 用途 |
| :--- | :--- | :--- |
| `scripts/paper_eval/common.py` | `select_task(task)` | 加载已准备好的 `xarray` / `sphinx` / `prettier` 镜像与冻结轨迹 |
| `scripts/paper_eval/common.py` | `run_graph(mode, round_num, output, graph, scaling=N)` | 一键运行单轮完整多分支图（`scaling=None` 为 E1 四并发七分支，`scaling=N` 为 E2 同构并发），自动采集 PFN、文件缓存、`cgroup peak`、50 ms 内存积分、`capture-timing`、补丁与零残留验证 |
| `scripts/paper_eval/common.py` | `matrix(task, rounds=2, scaling=None)` | 串行交替顺序（`O→I / I→O`）执行多轮对照并写入标准 `/mnt/IDAX_sandbox/results/p4.json` |
| `scripts/paper_eval/common.py` | `MemoryIntegral(cgroup, output)` | 启动/停止 50 ms 周期 `cgroup memory.current` 采样并计算梯形积分（`GiB·s`） |
| `scripts/paper_eval/mechanisms.py` | `Session(mode, cgroup, output, ...)`、`file_sharing(...)` | 适合自定义微实验（如 E3 多代链、E4 人工热点文件）：封装服务启停、沙箱操作与逐页 `GPA→HVA→Host PFN` 共享证据导出 |
| `tests/p4.py` | `cli(...)`、`http(...)`、`start_service(...)`、`observe(...)` | 底层 `aenv` CLI、HTTP `/fork`、带 cgroup 启动 AgentENV server 及单次暂停式 PFN 采样 |
| `scripts/lifecycle.py` | `processes()`、`cleanup_wait(...)`、`native_server_fds()` | 严格校验实验结束后进程、ublk 设备与 native 来源 FD 零残留 |

### 2.3 新实验脚本最小完整模板

假设要新增一个实验 **E5：测试 Xarray 在不同预填预算（`0` vs `128 KiB` vs `1 MiB`）下的 4 并发表现**。

**第 1 步**：创建脚本 `IDAX_sandbox/scripts/paper_eval/e5_prefault_sweep.py`：
```python
#!/usr/bin/env python3
"""Custom experiment E5: sweep IDAX_RESTORE_PREFAULT_BYTES on Xarray 4-way scaling."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

ROOT = Path('/mnt/IDAX_sandbox')
sys.path[:0] = [str(ROOT / 'scripts/paper_eval'), str(ROOT / 'tests'), str(ROOT / 'scripts')]
import common
import p4

def main():
    identity, graph = common.select_task('xarray')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    run_dir = ROOT / 'results/runs' / f'e5-prefault-{stamp}'
    run_dir.mkdir(parents=True, exist_ok=True)

    budgets = [0, 128 << 10, 1 << 20]
    runs = []
    for round_no in (1, 2):
        order = budgets if round_no % 2 == 1 else list(reversed(budgets))
        for budget in order:
            out = run_dir / f'r{round_no}-budget-{budget}'
            out.mkdir(parents=True, exist_ok=True)
            os.environ['IDAX_RESTORE_PREFAULT_BYTES'] = str(budget)
            rec = common.run_graph('idax', round_no, out, graph, scaling=4)
            rec['prefault_budget_bytes'] = budget
            runs.append(rec)

    summary = {
        'experiment': 'e5-prefault-sweep',
        'task': identity,
        'run': str(run_dir.relative_to(ROOT)),
        'passed': all(r.get('passed') for r in runs),
        'runs': runs,
    }
    common.save(run_dir / 'result.json', summary)
    # lab.py 会自动收集 /mnt/IDAX_sandbox/results/p4.json 作为本次运行摘要
    common.save(ROOT / 'results/p4.json', summary)
    assert summary['passed'], 'one or more E5 runs failed'

if __name__ == '__main__':
    main()
```

**第 2 步**：通过 `benchmark.py` 启动受控实验（自动锁频 2 GHz、关 KSM、隔离输出目录）：
```bash
sudo -n python3 IDAX_sandbox/scripts/benchmark.py \
  --output-dir IDAX_sandbox/results/e5-prefault \
  --test-script scripts/paper_eval/e5_prefault_sweep.py
```

**第 3 步**：查看结果——轻量化摘要自动保存在 `IDAX_sandbox/results/e5-prefault/p4-lab.json`，主机配置记录在 `benchmark-host.json`，逐命令与时间线原件保存在 `IDAX_sandbox/results/e5-prefault/runs/`（已被 `.gitignore` 忽略，不污染 Git）。

---

## 3. 接入新的工作负载（冻结代码仓库任务）

如果要将第四个真实仓库任务（例如 `django-xxxx`）纳入 Firecracker 评估：
1. **准备固定根镜像与冻结轨迹**：
   - 将仓库环境镜像保存为 `idaxfs/build/sparse-agent-fixtures/<repo>/base.ext4`；
   - 按 `moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/` 格式整理 `task.json`、`rollouts.json` 及 `segments/<seg>/actions.tsv`。
2. **注册到 `IDAX_sandbox/scripts/paper_eval/prepare.py`**：
   - 在 `TASKS` 字典中新增一项，指定 `fixture`（`base.ext4` 路径）、`trace`（轨迹目录）、`image`（本地 registry 镜像名）和 `base_commit`；
   - 运行 `python3 IDAX_sandbox/scripts/paper_eval/prepare.py` 一次性将其打包推送至本地 registry 并生成 `build/workload/tasks/<task>/identity.json`。
3. **在实验脚本中调用**：直接通过 `common.select_task('<task>')` + `common.matrix('<task>', rounds=3)` 即可运行完整对比。

---

## 4. 接入新的消融或优化开关

建议沿用现有三层透传约定，保持**默认值为已验证的生产行为**，开关只通过环境变量向后兼容地覆盖：
1. **配置/控制面开关**（如开启某项 AgentENV 特性）：在 `IDAX_sandbox/scripts/configure.py` 读取环境变量写入 `runtime/<mode>.toml`，或在 `src/agentenv/idax.rs` 的 `Config` 结构体中添加字段（修改后重编 `server`）。
2. **捕获/恢复策略开关**（如调整交接批次或重连策略）：直接在 `IDAX_sandbox/scripts/broker.py` 读取 `os.environ.get('IDAX_MY_FLAG', 'default')`（纯 Python，改完即生效，无需重编）。
3. **VMM 设备/内存开关**（如调整预填或 RAM 导出逻辑）：在 `IDAX_sandbox/src/firecracker/idax.rs` 或 `dirty_ranges.inc` 读取环境变量或 Unix socket JSON 参数（修改后执行 `bash IDAX_sandbox/scripts/build-firecracker.sh`）。
4. **实验侧记录**：务必将当前开关取值写入结果 `record` JSON，确保后续汇总脚本与审计可精确追溯。

---

## 5. 在独立 `idaxfs/` 中扩展新实验

如果你要直接在独立文件系统原型（QEMU + KVM）上修改内核/QEMU 并开展新对照：
1. **冻结新实现快照**：完成编译后，用 `experiment_support.freeze(Path('build/my-exp-idax'))` 冻结本次内核、QEMU 与 Rust 二进制的完整副本（写入 `inventory.json`）；
2. **调整特性开关**：修改副本内的 `lightweight-features.json`（或通过 `native_e1.py` 参数覆盖）；
3. **运行指定子集场景**：
   ```bash
   cd idaxfs && source env.sh
   /usr/bin/python3 performance/scripts/core_agent_suite.py \
     --output results/my-exp/xarray \
     --implementation build/my-exp-idax \
     --counts 7 --tasks xarray-6992 --strategies bpo tvcache-parallel --pairs 2 \
     --checkpoint-diagnostic
   ```
4. **添加新微基准**：参考 `idaxfs/performance/scripts/lightweight_k1.py` / `k2.py` / `k3.py`，复用 `benchmarks/support/` 中的 `cpu_profile.py`、`window_profile.py`、`host_pages.py` 与 `agent_cache.py` 即可快速搭建具备统一 `CLOCK_MONOTONIC` 时钟与宿主 PFN 并集统计的专项实验。

---

> **上一篇**：[04. 测试与验证体系](04-testing-and-verification.md) · **返回总览**：[IncrementalDAX 技术文档首页](../README.md)
