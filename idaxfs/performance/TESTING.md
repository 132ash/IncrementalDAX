# 性能实验复现

最新 C1 的逐工具轮、fanout、读写回归和重算命令见[checkpoint 阶段复现](../improvement/20261129-checkpoint-latency/TESTING.md)。本页保留 S/M 基线和共享输入的复现方法。

命令在 `incremental-dax/` 执行。先按[构建说明](../docs/BUILD.md)准备 basic/KASAN 内核、测量宿主、QEMU 和两侧后端。每次实验使用新输出目录，运行器保存原始记录并清理私有 VM/磁盘。

## 1. 当前 S1 与 OverlayBD

当前 S1 必须显式选择预生成清单、二进制发布和按层绑定。以下参数与最终启动优化相同：

```bash
common=(--reporting-order 9 --reclaim inference --descriptors trained
        --source-policy adaptive --min-native-bytes 524288
        --dense-hint-bytes 65536 --hint-cache on
        --startup-profile timing --catalog-format prepared-binary
        --omit-empty --source-bindings envelope)

python3 performance/scripts/demand_fanout_lab.py \
  --output results/performance/current-app \
  --fixture-disk build/memory-layout-files/fixture.ext4 \
  --stage app app-branch --systems s1 overlaybd --rounds 3 "${common[@]}"

python3 performance/scripts/demand_fanout_lab.py \
  --output results/performance/current-reads \
  --stage startup-read access sparse branch \
  --systems s1 overlaybd --rounds 3 "${common[@]}"
```

`app-branch` 每个运行样本包含四台 VM。`startup-read` 为三个独立文件的组合冷读；`access/sparse/branch` 保留先前各组定义。启动 timing 包装在应用工具前撤销。函数诊断改用 `--startup-profile cpu` 单独运行。

这些命令用于下一批当前对照；已经保存的 S1 四实例/组合读直接对照是 S0。当前 `startup_acceptance.py` 的回退预算按 S1/S0 定义，重现原验收需使用第 3 节的版本组合。

## 2. 应用镜像、训练与离线清单

已完成实验的输入为 `build/memory-layout-files/fixture.ext4`。它由原始 Xarray fixture、独立训练观察和文件布局工具构成；外层 fixture 是 12 GiB 打包盘，里面的任务 ext4 逻辑大小为 6 GiB。

重建时，`memory_layout.py --source` 指定原始 `base.ext4`，`--training` 指定含 `common_cache.instances[0].files` 的训练 JSON，`--output` 指定新目录。`--mode files` 为最终文件级布局，`ranges` 为历史范围布局对照。脚本需要 loop mount 权限，复制文件并直接核对内容和属性。

```bash
python3 performance/scripts/memory_layout.py --help
python3 performance/scripts/memory_fixture.py --help
```

`memory_fixture.py <布局目录> --training <训练JSON>` 打包输入，可通过 `--catalog` 和 `--manifest` 加入预生成文件，通过 `--output` 指定新 fixture 路径。原始任务镜像保存在 build/，固定轨迹及最终布局使用的训练范围在[输入目录](../benchmarks/fixtures/sparse-agent/)；训练参数使用 `--training benchmarks/fixtures/sparse-agent/xarray-training.json`。

对应既有布局的清单可这样编译和检查：

```bash
python3 performance/scripts/startup_catalog.py compile \
  --manifest build/checkpoint-offline-a/base-manifest.json \
  --raw build/memory-layout-files/base.ext4 \
  --packed build/memory-layout-files/packed \
  --output build/startup-app/base.prepared

python3 performance/scripts/startup_catalog.py inspect \
  --raw build/memory-layout-files/base.ext4 \
  --packed build/memory-layout-files/packed \
  --output build/startup-app/base.prepared
```

manifest 必须对应同一份镜像布局。更换内容、布局、训练记录或共享策略时重新生成，避免使用其他镜像的 inode/FIEMAP。运行器可在循环前编译一次清单，或复用 fixture 中的 `base.prepared`；每个计时样本仍清除正文和清单缓存。[格式说明](../docs/SOURCE-CATALOG.md)

## 3. 重现 S0/S1 启动验收

需要原冻结 `build/startup-preparation-s0`，S1 使用当前实现。沿用第 1 节 common 参数：

```bash
python3 performance/scripts/demand_fanout_lab.py \
  --output results/performance/startup-recheck/app \
  --fixture-disk build/memory-layout-files/fixture.ext4 \
  --stage app --systems s0 s1 overlaybd --rounds 3 "${common[@]}"

python3 performance/scripts/demand_fanout_lab.py \
  --output results/performance/startup-recheck/branch \
  --fixture-disk build/memory-layout-files/fixture.ext4 \
  --stage app-branch --systems s0 s1 --rounds 3 "${common[@]}"

python3 performance/scripts/demand_fanout_lab.py \
  --output results/performance/startup-recheck/read \
  --stage startup-read --systems s1 s0 --rounds 1 "${common[@]}"

python3 performance/scripts/startup_acceptance.py \
  results/performance/startup-recheck/app \
  results/performance/startup-recheck/branch \
  results/performance/startup-recheck/read \
  --output results/performance/startup-recheck/summary.json
```

原始最终样本为 app 三轮、branch 首轮加两轮、read-confirm 一轮；较早的 `final/read` 计时诊断已删除。重算原验收时只选择这四个有效批次。

## 4. 内存优化版和机制消融

`--systems n0 native overlaybd` 对应内存优化阶段的三方定义；n0 读取 `build/memory-footprint-n0`。`native` 使用当前代码的旧清单入口。重现原始 M 数值还需匹配当时冻结源码和构建；当前入口用于比较同一代码下不同准备方式。

```bash
python3 performance/scripts/memory_suite.py \
  --output results/performance/memory-recheck \
  --min-native-bytes 524288 --dense-hint-bytes 65536
```

该套件包含五组性能、独立观察、消融、KASAN 和 32 代运行。只检查某项改动时，直接调用 `demand_fanout_lab.py` 的对应 stage。

| 对照参数 | 观察内容 |
| --- | --- |
| `--reclaim off` / `stage` / `budget` / `inference` | 回收释放量、CPU、峰值和下一工具等待 |
| `--descriptors full` / `trained` / `demand` | 设备描述与首访登记 |
| `--source-policy full` / `adaptive` | 来源大页、超取和冷读 |
| `--min-native-bytes 0` | 小文件也参与共享的成本 |
| `--hint-cache off` | 策略通知与首访等待 |
| `--dense-hint-bytes 262144` | 更细来源驻留与读时延 |
| `--stagger-ms 250` | 不同 VM 工具进度错开 |

更改 S1 策略时重编对应产物。`--compact off` 是旧清单入口的表示对照；S1 基础清单始终只读映射。普通回收与详细 `--detail-cache` 观察分别运行。

## 5. 重算已有结果

整合报告从 71 个原始样本重新计算，不启动 VM、不改写原始样本：

```bash
python3 performance/scripts/consolidated_report.py
```

输出为 `performance/data/comparison-20261129.json` 和 `.csv`，每项包含版本、有效配对数、绝对中位数、范围、配对比值及原始路径。M 的归档 summary 用作样本选择，每条 metrics 都重新读取原始 JSON 并核对；S 的四个批次直接重新汇总。

单独重算 S 的验收到新文件：

```bash
mkdir -p results/performance
python3 performance/scripts/startup_acceptance.py \
  performance/data/20261129-startup-preparation/final/app \
  performance/data/20261129-startup-preparation/final/branch \
  performance/data/20261129-startup-preparation/final/branch-additional \
  performance/data/20261129-startup-preparation/final/read-confirm \
  --output results/performance/startup-acceptance.json
```

`memory_results.py <新批次> --cache <独立观察> --additional <追加批次>` 用于新的 M 风格三方样本，它会写该批次的 summary。旧实验报告脚本已删除；当前运行与统计入口见[脚本索引](scripts/README.md)。

## 6. 正确性与保存内容

功能命令见[docs/TESTING.md](../docs/TESTING.md)。新实验在 results/ 保存原始动作、冷态核对、来源 PFN、FD 标志、内核日志、设备描述及清理记录；新结果同时记录离线成本、启动和首工具、完整 ready、工具耗时、PFN、峰值及后台回收 CPU。

Git 中保留用于重算的测量、验证和小型元数据；完整日志、清单、重复源码及历史归档已删除，具体边界见[数据索引](data/README.md)。新的 VM 性能矩阵按[实验计划](PLAN.md)执行。
