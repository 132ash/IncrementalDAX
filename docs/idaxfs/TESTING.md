# 正确性测试与复现

命令在 `incremental-dax/` 执行。构建环境见[build.md](details/build.md)，性能实验见[运行方法](../performance/TESTING.md)。源码验证与性能计时分别保存记录。

## 测试层级

| 测试组 | 内容 | 执行范围 |
| --- | --- | --- |
| Rust 存储 | 层、索引、稳定槽、发布、引用、同步与恢复 | overlaybd／ublk 构建 |
| Python 单元 | 池准备、成员增量、控制通道、映射与保存协议 | 当前主机 |
| 文件系统 | 文件、目录、链接、截断、打洞与压力 | basic；按改动补 KASAN／KCSAN |
| 准备与转换 | 重复、取消、部分失败、双写者、登记失败、无索引准备、短输入 | basic／KASAN／KCSAN |
| 映射与回收 | mmap 别名、fork、mprotect、MAP_PRIVATE、外部固定页、压力回收 | 三种内核及驻留限额 |
| 跨代与持久化 | 两次封存、未消费页清理、旧快照、fsync、独立重启 | 三种内核 |
| 特殊边界 | 普通 DAX、透明大页回退、同步方式和发布故障 | 定向用例 |

KASAN 检查内存越界和释放后访问，KCSAN 检查并发竞争。结果保留内核完整报告；修复后重跑对应组。内容使用逐字节比较，封存镜像独立执行 e2fsck。

## 常规命令

```bash
source env.sh
cargo test --features overlaybd
cargo test --features ublk
python3 -m unittest discover -s tests/unit -v
bash linux/host-kvm/modules.sh load
python3 tests/guest/seal/run.py --profile basic --preserve-ept \
  --mapping-checks --prepare-pool --core-stress --resident-pages 1024 \
  --output results/validation/seal-basic
python3 tests/guest/memory/run.py --profile basic --persist --restart \
  --output results/validation/memory-basic
python3 tests/guest/filesystem/run.py --profile basic --stress \
  --validation-dir results/validation/filesystem-basic
python3 linux/env/probe.py --log results/validation/ordinary-dax.log
```

seal 与 memory 的 `--profile` 替换为 `kasan`、`kcsan`，分别使用新的输出目录。KCSAN seal 采用短并发组，省略 `--core-stress`。`--resident-pages 1024` 对应 4 MiB 活动驻留限额；用例通过更大工作集触发回收。

## 同步、故障与共享

```bash
for point in after-memory during-data after-root after-ack; do
  python3 tests/guest/memory/run.py --persist --fault "$point" \
    --output "results/validation/fault-$point"
  python3 tests/guest/memory/run.py --persist --fault "$point" --publication-loss \
    --output "results/validation/loss-$point"
done
for kind in fdatasync dsync block; do
  python3 tests/guest/memory/run.py --persist --sync-kind "$kind" \
    --output "results/validation/sync-$kind"
done
python3 tests/guest/memory/run.py --persist --restart --shared-mib 256 \
  --output results/validation/sharing
python3 tests/guest/seal/protect.py --preserve-ept \
  --output results/validation/protection
```

故障测试覆盖保存和确认的边界；发布中断测试恢复已发布命名根。共享测试在生产 VM 退出后启动两个消费者，核对 65,536 页宿主 PFN，每个消费者覆盖 4 MiB 后检查私有页与剩余共享页。

## 大页与记录

透明大页验证使用独立内核构建目录，从 basic 配置启用 `TRANSPARENT_HUGEPAGE`、`TRANSPARENT_HUGEPAGE_ALWAYS` 和 `FS_DAX_PMD`。通过 `seal/run.py --kernel 构建目录/arch/x86/boot/bzImage --mapping-checks --prepare-pool --preserve-ept` 运行，记录实际 PMD 尝试与 4 KiB 回退。PMD 是覆盖 2 MiB 范围的页表层级。

原始日志和结果放在 `results/validation/`，运行盘放在 `runtime/runs/`。完成独立验证后保存命令、配置、日志和 JSON，再清理该次 VM 临时盘。所有 VM 结束后执行 `bash linux/host-kvm/modules.sh restore`。当前已有验证见[证据索引](../performance/evidence/README.md)。
