# 04. 测试与验证体系（Testing & Verification）

## 当前评测的核验入口

复算[实采轨迹与图记录](../evaluation/trajectories.md)的公开表时，在仓库根目录运行下列命令。它们不调用模型、不启动 VM。修改评测入口时先按[测试分工](../../evaluation/workloads/README.md#测试分工)运行 `evaluation/run.sh test`。

~~~bash
evaluation/run.sh corpus verify
evaluation/run.sh e2e verify c4
evaluation/run.sh e2e verify maven
~~~

| 要核验的问题 | 证据与口径 |
| --- | --- |
| 是否跑了同一张图 | 对照[采样表](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/sampling.csv)、[原三组](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/cost.csv)和[工程批](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/cost.csv)的 `digest`。另核对 `build`、后备、资源预算和反馈。冻结成功与计时通过分开记录 |
| 整组是否省内存 | 取 cgroup 峰值、并发均值及内存时间积，结合[终验窗口](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/terminal.csv)判断峰值阶段。检查点与后台报告计数会被继承，不能相加充当节省量 |
| 封存文件是否物理共享 | [独立双 VM 验证](../../improvements/dax-readahead/results/ACCEPTANCE.md)核对同版本、同偏移的宿主页框、普通源页新增量和写入隔离。正式成本回放不加页探针 |

下文覆盖独立文件系统、集成栈和早期宿主扩展测试。应用评测以[统一命令](../../evaluation/README.md)和各批次验收范围为准。

---

## 1. 独立文件系统 `idaxfs/` 测试矩阵

以下命令均在 `idaxfs/` 目录下执行（请使用 `/usr/bin/python3` 以确保支持 `os.memfd_create`）：

### 1.1 快速本地单元测试（无需启动 VM）
```bash
cd idaxfs && source env.sh

# 1. 校验补丁与源码同步状态
/usr/bin/python3 linux/idax/prepare.py

# 2. 性能脚本与控制器逻辑单测（含窗口策略恢复测试）
/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v

# 3. 通用控制器、索引与协议单测
/usr/bin/python3 -m unittest discover -s tests/unit -v

# 4. Host KVM 保留提示红黑树 C 测试（ASAN + UBSAN）
/usr/bin/python3 performance/scripts/lightweight_hints_test.py

# 5. Rust Native 存储服务单测（29 项，覆盖原位封层、CoW 索引、FLUSH 屏障与 10 个提交中断边界）
cargo test --features ublk --bin idax-overlaybd
```

### 1.2 真实 VM 集成测试与四阶段 KASAN / KCSAN 验证
通过 `demand_fanout_lab.py` 在真实 L1+L2 嵌套虚拟机中验证共享、写入隔离、分支交接与故障恢复：

```bash
# 基础冒烟与分支流程验证
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/basic --systems native --rounds 1 \
  --stage smoke branch

# KASAN + lockdep 调试内核四阶段完整验证（检测越界、UAF、锁顺序问题）
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/kasan --systems native --rounds 1 \
  --profile kasan \
  --stage smoke startup-lifecycle branch checkpoint-faults
```
*(若需排查并发数据竞争，先编译 `bash linux/env/build-kernel.sh kcsan`，再传入 `--profile kcsan`。)*

### 1.3 底层机制微基准（K1 / K2 / K3）与深度诊断
| 入口脚本 / 标识 | 验证核心机制 | 核心断言与关注指标 |
| :--- | :--- | :--- |
| `performance/scripts/lightweight_k1.py` | 当前集合游标 vs 历史全盘扫描（1k/100、10k/100、10k/1k） | 查询耗时、checkpoint `pause_ns`、Round 3 策略切换开销（`0.35–0.79 ms`） |
| `performance/scripts/lightweight_k2.py`（`c1/s1/c7/s7`） | 1 GiB 紧凑 `mmap` 窗口 + `< 512 KiB` 短期 `read` 窗口 | `read` 长期描述 `= 0`、`mmap` 描述 `= 0.500 MiB/VM`、退出后注册页 `= 0` |
| `performance/scripts/lightweight_k3.py` | 32 MiB 增量共享 + 32 代 `64 KiB` 覆写 + `BlockGC` | 每代写入 9 节点、0 正文复制、旧版本重放与来源 PFN 一致、GC 积压 `= 0` |
| 独立诊断标志 | `--cpu-profile` / `--cpu-counters` / `--checkpoint-diagnostic` / `prefault_profile=true` | Guest `cpu-clock`、Host `cycles:H` 锁调用栈、逐请求窗口/EPT 页计数 |

---

## 2. AgentENV 与 Firecracker

应用评测先用 `evaluation/run.sh test`。当前的[回放与切点验证](../../evaluation/README.md)使用同一执行器。修改底层模块时按问题选择下表中的检查。[嵌套宿主手册](../../IDAX_sandbox/docs/runbook.md)给出运行命令、镜像要求和资源规模。

| 修改范围 | 对应验证 |
| --- | --- |
| 宿主来源映射、只读分享与写隔离 | [P1](../../IDAX_sandbox/tests/p1.py) 比较两个 VM 的非零 mmap 页及宿主 PFN。D 另须证明与写入原页身份相同、旧 GPA 不能改动新来源、父退出后仍可读 |
| 命令行和资源释放 | [P0](../../IDAX_sandbox/tests/p0.py) 运行同栈 OverlayBD，[P2](../../IDAX_sandbox/tests/p2.py) 运行集成版并核对库文件共享 |
| 捕获、解冻和恢复 | [P3](../../IDAX_sandbox/tests/p3.py) 覆盖删父恢复、页复用和 seal、root、RAM 三处故障。离线重连检查见 [test_reconnect](../../IDAX_sandbox/tests/test_reconnect.py) |
| 压实与固定页 | [压实检查](../../IDAX_sandbox/tests/p3_compact.py) 借用 P4 的 Xarray 镜像，核对旧兄弟可读、写隔离和 `vmsplice` 固定页保护。Python broker 的独立检查见 [fork_compact](../../IDAX_sandbox/tests/fork_compact.py) |
| RAM 导出 | [常规构建](../../IDAX_sandbox/docs/runbook.md)检查 ZERO 与非连续 GPA。[实验构建](../../evaluation/setup/README.md)额外检查定向丢弃、旧脏位和无软件标记的重用 |

## 3. 独立机制与集成测试验收

构建阶段的 SHA-256 校验用于确认输入与产物身份。实验仍须按测量目标核对共享链路、结果、I/O、资源清理和发布内容。
1. **物理共享。** 独立页诊断验证 `mmap` 共享时，逐页核对 `文件偏移 → Guest PTE/GPA → VMM HVA → Host PFN`。`read()` 的用户缓冲区和进程 RSS 无法证明文件页共享。
2. **数据与执行一致性**：所有分支终态补丁（`git diff --binary`）逐字节相等，命令退出码向量与 pytest/Jest 计数一致；
3. **存储与回收核验。** 用根盘文件描述符的 `/proc/<pid>/fdinfo` 核对各层 `O_DIRECT`。A 的只读下层遵循 `a_direct_io`，可写上层始终缓冲，另核对 `a_damon` 与 guest 回读。C 需要正文直接 I/O 和持久 FLUSH 证据。分别记录 VMM 缓存和气球状态，A→C 仅报告系统整体差异。
4. **宿主资源零残留**：每组销毁后，新增的 Firecracker / `idax-native` / `broker` 进程、`/dev/ublkb*` 设备、native 来源 FD 差集均为 `0`，服务 `cgroup` 清空并删除，物理机 cpufreq 与 KSM 恢复原状；
5. **仓库合规检查**：提交前通过 `check_layout.py` 与 `check_git_contents.py --index`。

## 扩展实验

- 增加应用时，在[工作负载](../../evaluation/workloads/README.md)中定义镜像、固定源码树和反馈断言。使用同一执行器采样、脱敏、冻结和回放。新开关应能核对默认值、作用域和实际读回。阶段专用的验收与复算按[验收模板](../../improvements/ACCEPTANCE_TEMPLATE.md)保存。
- 扩展独立文件系统时，按[测试手册](../../idaxfs/performance/TESTING.md)锁定内核、QEMU 和 Rust 的构建副本，在副本中设置 `lightweight-features.json`。应用矩阵复用 [core_agent_suite.py](../../idaxfs/performance/scripts/core_agent_suite.py)，微基准参考 [K1](../../idaxfs/performance/scripts/lightweight_k1.py)、[K2](../../idaxfs/performance/scripts/lightweight_k2.py)、[K3](../../idaxfs/performance/scripts/lightweight_k3.py)。

[构建指南](03-build-and-environment.md) · [实现与验证](README.md)
