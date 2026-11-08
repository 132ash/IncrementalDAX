# 实验运行与结果重建

在 `incremental-dax/` 执行。先完成[构建](../docs/details/build.md)、[OverlayBD 构建](../docs/details/agentenv.md)和[正确性测试](../docs/TESTING.md)。所有性能 VM 串行运行，每轮交替系统顺序。

## 环境与首次写

```bash
source env.sh
export IDAX_BLOCK_TRANSPORT=ublk
export IDAX_HOST_WRITEBACK=shared
bash linux/host-kvm/modules.sh load
python3 benchmarks/experiments/frequency.py performance --state build/benchmark-frequency.json
python3 benchmarks/experiments/write_matrix.py --dry-run \
  --rounds 3 --systems idax,overlaybd --variants mapped,pool-huge,hot \
  --output results/current/write
python3 benchmarks/experiments/write_matrix.py \
  --rounds 3 --systems idax,overlaybd --variants mapped,pool-huge,hot \
  --output results/current/write
python3 benchmarks/experiments/write_report.py results/current/write \
  --output results/current/write-summary.json
```

`mapped` 为预读保留 mmap 后按需写入；`pool-huge` 为 IDAX 大页池准备后首次写；`hot` 为预写、fsync 后重复写。`pool-range` 使用普通页准备。`--sizes 4096,65536,262144` 选择写调用大小。`--dry-run` 打印完整矩阵；正常执行保留命令、源码版本、退出码和小型 VM 记录，通过验证后清理该次运行盘。

## 读写与 checkpoint 单次入口

```bash
python3 benchmarks/experiments/case.py --system idax --kind read \
  --core --threads 1,4,16 --seconds 3 --output results/current/read-idax-0
python3 benchmarks/experiments/case.py --system overlaybd --kind read \
  --core --threads 1,4,16 --seconds 3 --output results/current/read-overlaybd-0
python3 benchmarks/experiments/case.py --system idax --kind write \
  --core --threads 1,4,16 --seconds 3 --output results/current/io-idax-0
python3 benchmarks/experiments/write_matrix.py --suite sync --variants mapped \
  --systems idax,overlaybd --rounds 3 --output results/current/sync
python3 benchmarks/experiments/case.py --system idax --kind mapped-immediate \
  --completion-mode memory --post-resume-seconds 3 --resource-detail \
  --output results/current/memory-checkpoint-0
python3 benchmarks/memory.py --inplace-seal --output results/current/memory-0
```

读写单次命令按系统配对重跑三轮，每轮使用新目录。`--core` 使用同文件负载；省略时使用四文件矩阵。`--write-modes 4,5,6,7,8` 对应同文件随机写、多文件随机写、多文件 64 KiB 顺序写、混合访问及同步写。同步组每个线程配置写 512 MiB，累计 128 次 fsync。

checkpoint 的 `--kind` 支持 `small-prepared`、`large-prepared`、`large-immediate`、`mapped-prepared`、`mapped-immediate`、`sustained` 和 `burst`。prepared 指 checkpoint 前完成 fsync 与来源登记；写入变体中的 pool 准备指首次写之前准备目标页，两者分别计量。

## 独立诊断

```bash
python3 benchmarks/experiments/write_matrix.py --systems idax --variants pool-huge \
  --rounds 1 --sizes 4096,65536 --mechanism --output results/current/mechanisms
python3 benchmarks/experiments/write_matrix.py --systems idax --variants pool-huge \
  --rounds 1 --profile --output results/current/profile
python3 benchmarks/experiments/write_matrix.py --systems idax --variants pool-huge \
  --rounds 1 --allocations --output results/current/allocations
python3 benchmarks/experiments/diagnose.py --results results/current \
  --output results/current/diagnostics
```

机制、CPU 栈及分配栈分别采集，统计口径见[诊断方法](../docs/details/measurement.md)。完成全部 VM 后恢复环境：

```bash
python3 benchmarks/experiments/frequency.py restore --state build/benchmark-frequency.json
bash linux/host-kvm/modules.sh restore
```

## 重建当前已发布结果

```bash
python3 benchmarks/summarize.py
```

该命令从 `performance/evidence/current.json` 生成三份详细表。若从完整原始记录重建，先在临时目录解开[证据归档](evidence/README.md)，运行 `write_report.py` 汇总其中的 `E-first`、`E-hot`、`E-overlaybd`，加 `--build p20 --source-revision 754ece0` 选择当前测量组。原始路径和命令保留测量时的名称。
