# fork_compact 实验

本目录独立保存本轮脚本、精简结果和报告。`results/**/runs/` 是被 Git 忽略的原始数据；不得覆盖 `results/paper-eval/` 或 `M1.5_fork/` 的历史实验。

## 构建与正确性

修改源文件后先运行 `apply-storage.py`、`apply-agentenv.py`、`apply-guest.py`，再分别构建 native、server、Firecracker、guest kernel 和 guest helper。完整构建入口为 `IDAX_sandbox/scripts/build.sh`。所有源码适配仅写入隔离的 `vendor/`，补丁由 apply 脚本更新。

```bash
source IDAX_sandbox/scripts/env.sh
cargo test --release --locked --manifest-path IDAX_sandbox/Cargo.toml
IDAX_COMPACT_TEST_REPORT="$IDAX_SANDBOX_ROOT/improvements/fork_compact/experiment/results/storage-300-new-run.json" cargo test --release --locked --manifest-path IDAX_sandbox/Cargo.toml compact_native_300_generations_and_bounded_gc
python3 IDAX_sandbox/tests/fork_compact.py
python3 IDAX_sandbox/tests/source_identity.py
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/p3-new-run
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/compact-new-run --test-script tests/p3_compact.py
```

存储测试覆盖 10 种覆写/零区/部分扇区模式、旧根可读、两个发布故障边界、真实 ImageFile + budget=64 GC 的 300 代链、空盘 40 代与旧格式兼容，以及 64 GiB 稀疏地址空间中只压缩节点、保持正文 inode 的测试。实际基础镜像的 slot 0 始终受保护；新建空盘没有共享基础前缀，保留旧槽位复用行为。VM 测试 C1/C2 逐页检查完整 PFN 链并保留私有 COW 数据；C3 用未读的 `vmsplice` pipe 持有真实 GUP 引用，检查先保留、释放 pin 后再回收。当前 Linux 对 `VM_MIXEDMAP` 的 `mlock()` 不设置 `VM_LOCKED`，因此不能用该调用的成功返回值冒充锁页证据。

## Phase 1 拆解

在仓库根目录运行（各 benchmark 串行执行，自动恢复频率和 KSM）：

```bash
python3 IDAX_sandbox/tests/fork_compact.py
bash IDAX_sandbox/scripts/build-firecracker.sh
source IDAX_sandbox/scripts/env.sh
cargo build --release --locked --target x86_64-unknown-linux-musl --manifest-path IDAX_sandbox/src/guest-helper/Cargo.toml
bash IDAX_sandbox/scripts/build-tools.sh
sudo -n python3 IDAX_sandbox/scripts/lab.py --phase p3 --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/phase1-p3
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/phase1-xarray --test-script improvements/fork_compact/experiment/scripts/phase1_xarray.py
```

其余 cell 使用相同命令替换 `--test-script` 和独立 `--output-dir`：

| 脚本 | 工作负载与对照 |
| --- | --- |
| `phase1_xarray.py` | Xarray #6992，legacy/batch 各两轮，顺序反转 |
| `phase1_prettier.py` | Prettier #6604，同上 |
| `phase1_transport.py` | Xarray 的 E1 原始前缀与 early fork：未合并回复 / 合并回复 / 回复与来源均合并，各两轮 |
| `phase1_sync.py` | Xarray 的 E1 原始前缀与 early fork：batch / bundle / pre-sync / 两队列，各两轮 |
| `phase1_options.py` | reply / batch / bundle / pre-sync / 两队列 / readiness 各两轮 |
| `late.py` | Xarray，OverlayBD / M1.5 开关消融 / 新版各两轮，late 前不执行 repository snapshot |
| `handoff_workloads.py` | 多小文件、大文件、混合尺寸、覆写，各两轮交替 A/B，父与三子直接验证全部字节 |

以上真实回放沿用 `IDAX_REPLAY_DRAIN_HEAD=1`、4 并发/7 分支、相同的工具退出码和测试结果比较。`analyze_phase1.py` 从一组结果目录导出 `phase1-captures.csv`、精简 JSON 和 `phase1-ablation.svg`。中间结果仅表示对应 cell 已执行，四阶段是否验收以最终报告为准。

`IDAX_HANDOFF_BATCH=on|off` 控制来源准备合并、与 guest handoff 并行和 1024 条 VSOCK ranges 批次；guest 内部仍遵守每 ioctl 256 条、4096 extents 的原有上限。异步准备最多积压一个批次，恢复 eager 前必须等待线程并传播失败。

`IDAX_GUEST_REPLY_BATCH=on|off` 控制 helper 先将 JSON 序列化到有界缓冲再调用 write_all；默认 on。`off` 保留旧的逐格式片段输出，以隔离 VSOCK 包/VM exit 开销。1024 行的单元案例直接比较完整协议字节，旧写法调用 26,632 次 Write，新写法 1 次，短写仍由 write_all 完整处理。

最早的 `phase1-xarray` cell 使用 tools `.6`，尚未实现 reply batch；两轮完整回放发现来源 RPC 仅约 8 ms，而 ranges 往返的长尾达 430 ms、ioctl 仅约 5 ms。该 cell 保留为未奏效优化的证据，不与后续 `.7` 的数据混算。前缀 cell 仅用于拆解单个因素，不能替代七分支全程回归。

`IDAX_BUNDLE_BATCH_SYNC=on|off` 控制未发布 bundle 的三个 JSON 文件同步：三个文件先各自 fsync，按 root/image/idax 顺序 rename，再一次目录 fsync；外层捕获事务成功前不向调用方发布结果。普通单文件 atomic、正文 O_DIRECT 和存储 FLUSH 屏障不变。

`IDAX_PRE_FREEZE_SYNC=on|off` 默认为 off；`IDAX_NATIVE_QUEUES=1..16` 默认为 1。它们是待测参数，不能把 freeze 窗口缩短直接当作端到端收益。计时通过已有 `IDAX_FORK_TIMELINE` 启用额外 native I/O 快照，capture 结果包括单调时钟分解、RPC/ioctl 数量、Dirty/Writeback 和 bundle fsync 次数。

## F1–F4 正式矩阵

所有 benchmark 必须串行，不能与构建或其他 VM 实验重叠。统一命令如下；每次重跑选用新输出目录，保留失败记录。

```bash
sudo -n python3 IDAX_sandbox/scripts/benchmark.py --output-dir IDAX_sandbox/improvements/fork_compact/experiment/results/f1-xarray --test-script improvements/fork_compact/experiment/scripts/f1_xarray.py
```

| 输出 cell | 脚本 | 内容 |
| --- | --- | --- |
| f1-xarray / f1-sphinx / f1-prettier | f1_xarray.py / f1_sphinx.py / f1_prettier.py | 三配置、两轮反序、7 分支全程回放 |
| f1-late | late.py | 同样三配置两轮，无前置 snapshot |
| f2-final | f2.py | GC off / GC only / GC + selective compact，各 12 代、两轮；最终销毁竞态修复版本 |
| f3 | f3.py | 两个热层 + 两个碎片层；selective / full-suffix，两轮 |
| f4-final | f4.py | 预算 4，真实 VM 连续 12 代；修复旧恢复描述的观测问题 |
| handoff-density | handoff_workloads.py | 4,096 个小文件 / 大文件 / 混合 / 覆写，批量开关两轮 |
| f1-sphinx-repeat | f1_sphinx.py | 针对 CPU/PFN 信号的另两轮完整复测，保留原始全部样本 |

`f1.py` 的 `m1.5` 是同一构建关闭新增开关的行为消融；它不是重新编译的历史提交。历史报告仅作历史参考。Xarray 原回放的 `trace_index_state/001` 偶发退出码变化，在任何 fork 计时前验证；失败前缀保留诊断并新建 VM 重试，最多四次，禁止修改退出码或从已计时结果中挑选样本。

[analyze.py](scripts/analyze.py) 导出每轮 CSV、中位数、相对变化和三张 SVG。[export_evidence.py](scripts/export_evidence.py) 重新核对全部保存的 PFN 并导出小型坐标样本；[validate.py](scripts/validate.py) 检查最终矩阵、O_DIRECT、GC 预算及清理证据。原始结果在 `results/<cell>/runs/`，包括所有文件页的 `offset → GPA → HVA → PFN → source inode/offset` JSON/CSV。[报告](report.md) 给出完整口径与结果。

超过 1 MiB 的报告由 [artifacts.py](scripts/artifacts.py) 将重复的 observation/capture 数组保留在被忽略的原始目录；发布摘要含 `detail_report` 精确路径，分析和验收自动读取完整版本。原始文件由 sudo benchmark 生成，整理时使用相同权限：

```bash
sudo -n python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/artifacts.py f2-observer f2-final f3 f4-final
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/analyze.py
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/export_evidence.py
python3 IDAX_sandbox/improvements/fork_compact/experiment/scripts/validate.py
```

失败或被后续修复替代的 cell 保留在原目录。`f2`、`f4` 遇到旧恢复描述缺文件；`f2-observer` 完成全部代次，但销毁后 GC 日志记录退休目录并发消失。最终数据使用 `f2-final`、`f4-final`。存在当前 `native/image.json` 时，观测器不再将历史 `idax-restored/image.json` 当作当前根，当前 live root 缺文件仍失败。GC 仅将已退休目录的 ENOENT 记为 `already_removed`；不计为自身 unlink/回收字节，其余错误仍保留。

F2 同时导出整体 PFN、rootfs 正文 PFN、索引 PFN 和 RAM backing PFN。native 的收敛不代表 RAM 快照历史层已经收敛。

最终结果包含原三仓库与独立 late 的 24 次完整回放、Sphinx 补充 6 次回放、F2 的 72 代、F4 的 12 代、F3 的四次共享对照及 16 次文件密度对照。全部原始样本保留；Sphinx 复测单独统计，并未用复测替换原 CPU 异常值。PFN 导出器重新核对全部 84 个活链代次，发布坐标样本及完整原件路径。

`.10` guest/VMM/tools 构建在最终矩阵中保持一致。AgentENV 在原 F1/F3 后修正退休目录的 ENOENT 竞态分类并重建 server；F2-final、F4-final、密度对照和 Sphinx 复测使用该修复。详细版本边界及未达性能目标见报告，工程与清理验收见 [checks-final.json](checks-final.json) 和 [validation-final.json](validation-final.json)。

## 默认策略与计数口径

| 开关 | 默认 | 含义 |
| --- | --- | --- |
| IDAX_GUEST_REPLY_BATCH | on | 有界 JSON 缓冲，减少 VSOCK 短写 |
| IDAX_HANDOFF_BATCH | on | 来源批量准备与 guest handoff 重叠 |
| IDAX_BUNDLE_BATCH_SYNC | on | 三文件同步后单次目录 fsync |
| IDAX_BROKER_READY_POLL | on | 1–8 ms 退避轮询；off 为旧 20 ms |
| IDAX_PRE_FREEZE_SYNC / IDAX_NATIVE_QUEUES | off / 1 | 保留实验参数，默认值由端到端结果决定 |
| IDAX_RETIRED_BINDINGS / IDAX_BINDING_DRAIN | on / on | 释放不再可达且 refs=0 的来源；有引用则保守保留 |
| IDAX_NATIVE_GC | on | 受管目录增量回收，与 image-cache GC 独立 |
| IDAX_NATIVE_GC_BUDGET / IDAX_NATIVE_GC_INTERVAL_MS | 64 / 1000 | 单步扫描上限 / 后台间隔；生命周期事件可提前唤醒 |
| IDAX_NATIVE_GC_TRACE | 未设置 | 可选 JSONL 指标路径 |
| IDAX_COMPACT_MODE / IDAX_COMPACT_SELECTIVE | auto / on | off、force 及 full-suffix 消融 |
| IDAX_COMPACT_MAX_SOURCES / IDAX_COMPACT_MAX_NODES | 24 / 24 | 合法范围 4–128，预留发布槽位 |
| IDAX_COMPACT_MIN_LIVENESS | 0.30 | 候选正文存活比例阈值 |
| IDAX_COMPACT_MIN_RECLAIM_BYTES | 33554432 | 低存活来源死空间之和阈值 |

NativeGC 的 `removed_bytes` 是删除链接的逻辑字节，不能当作磁盘回收量；`reclaimed_disk_blocks_bytes` 仅累计 GC unlink 时最后一个链接对应的 `st_blocks`。若最后链接由原有 TempDir 生命周期删除，其回收体现在按 inode 去重的实际磁盘下降中；`already_removed` 记录退休目录中由另一生命周期清理删除的条目。`pending_candidates` 是已发现的待回收项，未声称代表尚未扫描目录的总量。F2 的 native 磁盘曲线排除共享基础镜像，另保留全存储目录占用；RAM 快照祖先链与 native 来源回收分别观察。
