# 关键语义验证

语义验证确认共享、私有写入、文件同步和 checkpoint 的可见内容。性能实验及计时方式集中在 [performance/TESTING.md](../performance/TESTING.md)。下一版各阶段的验收条件见[新路线测试计划](../improvement/20261112-overlaybd-native/TESTING.md)。

## 检查内容

| 检查 | 最小场景 | 通过条件 |
| --- | --- | --- |
| 共享与私有化 | 两个 VM 读取同一文件，一个 VM 做整页和部分页写 | 未修改范围共享宿主 PFN；写入只改变当前 VM；部分页其余字节保持原值 |
| read/write/mmap 一致性 | 同文件两个 MAP_SHARED 别名，交替 pwrite 和映射写；保留一个 MAP_PRIVATE 副本 | 文件及共享别名看到同一内容，匿名副本保留自身内容 |
| 文件布局 | truncate、打洞、重分配、删除并保持打开描述符 | 内容、文件大小、空洞和存活描述符符合文件语义 |
| 文件同步 | 写入后分别 fsync、fdatasync、O_DSYNC，关闭后重开 | 同步返回后数据和必要索引可恢复；逐字节内容一致 |
| checkpoint | 两次写入和封层，父实例继续写，分别打开旧快照 | 各快照保持对应版本，父实例的新写入独立，文件系统检查通过 |
| 发布中断恢复 | 在数据完成、根发布、完成确认边界停止服务并重启 | 恢复到已完成的持久版本，重复请求取得同一结果 |
| 来源生命周期 | 保留旧快照，关闭生产 VM，再打开消费者；最后释放旧快照 | 引用期间来源有效，释放后对应绑定及对象退出 |

内容直接逐字节比较；封存文件系统独立执行 e2fsck。页共享以宿主 PFN 判断。记录命令、配置、比较结果、内核报告和汇总 JSON。

## 现有实现入口

在 `incremental-dax/` 执行，环境见[构建文档](BUILD.md)：

```bash
source env.sh
cargo test --features ublk
python3 -m unittest discover -s tests/unit -v
bash linux/host-kvm/modules.sh load
python3 tests/guest/seal/run.py --profile basic --preserve-ept \
  --mapping-checks --prepare-pool --output results/validation/seal-basic
python3 tests/guest/memory/run.py --profile basic --persist --restart \
  --output results/validation/memory-basic
python3 tests/guest/filesystem/run.py --profile basic \
  --validation-dir results/validation/filesystem-basic
```

同步定向检查使用 `tests/guest/memory/run.py --persist --sync-kind fdatasync`，同一入口支持 `dsync` 和 `block`。发布中断由 `--fault after-root` 配合 `--publication-loss` 检查。两消费者共享由 `--persist --restart --shared-mib 256` 检查。

KASAN 用于页引用与内存访问改动，KCSAN 用于锁和并发状态改动；运行对应检查组。压力回收使用 seal 的 `--resident-pages 1024`，以大于 4 MiB 的工作集触发回收。检查内核与性能内核分别运行。

以上命令覆盖当前池实现。新路线在各阶段接入同样的内容与同步检查，实验范围按阶段验收表选择。

## 内存与计时口径

内存报告以宿主物理页并集表达实际正文占用，分别列出 QEMU、后端、控制器和 backing 文件。PSS 定位组件；guest Cached、Slab、PageTables 和设备描述用于解释 QEMU 内部组成。

checkpoint 分别计量应用暂停、请求至 durable、恢复后首遍访问和首次 fsync。普通 IO 同时记录 syscall 时间和包含同步的总时间。正式计时使用正常运行路径，函数与 CPU 诊断独立执行。

配置、统计和 PFN 去重细节由 [performance/CONFIGURATIONS.md](../performance/CONFIGURATIONS.md)维护。原始结果保存在对应实验数据目录。完成记录后清理本次临时盘，所有 VM 退出后执行 `bash linux/host-kvm/modules.sh restore`。
