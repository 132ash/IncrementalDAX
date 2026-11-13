# 关键实验

在 `incremental-dax/` 执行。构建与guest准备见[构建文档](../docs/BUILD.md)。现有脚本使用当前已实现的Session和checkpoint接口；新路线逐阶段替换会话适配层，负载与计时边界保持一致。阶段目标见[新计划](../improvement/20261112-overlaybd-native/README.md)。

聚焦实验共用IO探针，运行前编译一次：

```bash
mkdir -p build
cc -O2 -pthread performance/scripts/io_probe.c -o build/memory-io-probe
```

## 1. 普通工作区与1/4 VM内存

Prettier完整源码上的浏览、搜索、编辑、原子保存、两次checkpoint与恢复读取。正式计时和内存观察分别运行。

```bash
python3 performance/scripts/run.py --apps prettier --vms 1 4 --rounds 3 --memory-rounds 3 --base-cache evict --dry-run
python3 performance/scripts/run.py --apps prettier --vms 1 4 --rounds 3 --memory-rounds 3 --base-cache evict --output performance/data/workspace-next
python3 performance/scripts/report.py performance/data/workspace-next
python3 performance/scripts/breakdown.py performance/data/workspace-next
```

准备源码位于 `build/prettier-6604/testbed`，也可通过 `--sources` 提供包含任务目录的路径。默认运行器导出固定任务版本，生成共用ext4输入及逐字节参考，并在结束后释放实验VM和临时盘。`--apps sphinx xarray` 用于复现其他历史工作区。

观察：首条status与后续热命令分别比较；1/4 VM的共享正文、进程/描述成本和物理总量分别报告。基础层准备缓存在每组启动前驱逐，避免将镜像打包残留算作共享收益。

## 2. 4 KiB IO、fsync与大块写

```bash
python3 performance/scripts/focused.py --kind io --buffers 4 overlaybd --rounds 3 --checkpoint-io --output performance/data/io-next
```

保留七项既有探针：单线程4 KiB热读、四线程4 KiB热读、4 KiB写每16次fsync，以及64 KiB、256 KiB、1 MiB、4 MiB写。它们同时覆盖guest每次调用成本、同步频率、并发队列和大请求拆分。每项记录实际IO次数、fsync累计耗时、后端CPU及传输计数。

`--checkpoint-io` 在256 MiB写集后保存checkpoint，记录保存前后内存，并在生产者退出后读回完整正文。当前恢复访问计时针对256 KiB的`/history`，执行两遍pread和fsync后等待DURABLE；新计划E3将其替换为目标写集的完整mmap首遍，并统一durable后恢复的计时顺序。这一入口测量当前私有热页；首次共享转私有、无mmap与已映射PTE的配对实验由新计划中的转换阶段扩展。

## 3. mmap别名与转换一致性

```bash
python3 performance/scripts/focused.py --kind aliases --rounds 1 --output performance/data/aliases-next
```

覆盖共享零页别名、pwrite与mmap交叉修改、部分页写和两个checkpoint。核对各映射以及封层后的历史内容，复用已有内容参考。新路线在这一负载上增加转换计时与checkpoint后全工作集首遍读取。

## 4. 16代生命周期

```bash
python3 performance/scripts/focused.py --kind chain --generations 16 --patterns repeat append --windows 0 --rounds 1 --output performance/data/chain-next
```

分别重复覆盖同一页和每代修改新页；观察第1、2、16代及最后状态，生产者退出后从持久层启动新消费者，并逐代读回。该入口是当前IDAX生命周期实验，原生OverlayBD对照与新的共享绑定由新计划的生命周期阶段接入。

## 保存内容

每批保留配置、逐轮测量、内容验证结果及必要分项。工作区汇总生成 `analysis.json` 与 `samples.csv`；重点实验保存 `summary.json`。`report.py` 只依赖 `plan.json` 和 `summary.json`，历史工作区批次可直接重新汇总。

三轮性能结果按同轮配对计算，再按阶段阈值验收。出现退化时，只增加能区分原因的实验：首次/重复写区分转换成本，空PTE对照定位映射更新，冷/热首遍区分映射建立，fsync分项区分数据与索引提交，1/4 VM增量区分共享收益与每实例固定成本。

## Native 原位封层与部署

使用 `scripts/native_stages.py --stage e3|e4|e5|e6`、`scripts/native_vm.py` 和 `scripts/native_report.py`。完整命令、三对补至五对规则、KASAN pin 检查、恢复中断位置和 profile 解释见 [P3/P4 入口](../improvement/20261112-overlaybd-native/TESTING.md#p3p4-native-checkpoint-与部署入口)。结果写入显式指定的新目录；脚本删除 VM、ublk 和临时磁盘，保留 config、逐样本 JSON、CSV 与 cleanup。
