# checkpoint 优化与开销测量

这里保存增量 DAX 的性能改动说明、独立复现入口和实际测量。性能数字见 [测量结果](RESULTS.md)，正确性检查见 [验证记录](VALIDATION.md)。

## 本次改变

1. **guest 只替换本轮修改页。** 初始 extent 表保持不变，XArray 保存后续修改和 READY 页。同一逻辑页反复 checkpoint 会替换原条目，不累积历史查找链。安装时只分配、校验和替换本轮页；未修改页的映射与引用不动。
2. **绑定按物理区间合并并批量发送。** 宿主先按“文件身份、层、文件偏移”合并授权的连续区间，再通过一次 QMP 批量绑定同一文件的多个区间。即使逻辑修改位置分散，upper 中的物理槽位仍连续，一轮通常只新增一条绑定。不会跨越未经授权的空洞。重试复用已确认范围；批量失败回滚新建记录。
3. **guest 合并绑定引用。** 一个视图对一个 binding 只持一个设备引用，内部记录实际覆盖的逻辑页数。后续页复用已校验的不可变绑定信息，避免逐页 MMIO。最后一个使用页被替换后释放引用，旧初始 extent 元数据不会把无用绑定一直保活。
4. **checkpoint 合并写回。** 文件 PTE 全部撤销后，私有页在 upper 锁下稳定，按物理槽位排列后合并 BIO，直接使用原私有页。成功写回后清除该轮 mmap 写标记，冻结流程的后续 flush 不再重复写相同页。普通运行期间仍保持原来的保守写回语义；checkpoint 中止后，新写 fault 会重新设置标记。
5. **宿主运行时表按修改页更新。** `RuntimeTable.apply()` 不扫描旧表。只有创建子实例或恢复布局时才 `export()`，按区间和已有覆盖项合并，不展开全部逻辑页；当前控制流程把它放到父实例恢复后。
6. **持久索引读取减少系统调用。** 通过一次只读 mmap 访问只追加的节点文件，代替每个节点两次 pread；保留节点边界、长度、树形及循环检查。这仍会重建当前根可达的索引节点，并未实现持久索引的按需加载。

guest 的校验、内存预留及新 upper 打开先全部完成，再修改活跃映射；失败时撤销临时引用和预留，原视图可以重试。批量绑定使用固定 DAX 窗口，没有为每个修改页新增 KVM memory slot。

## 如何理解开销

数据封层继续复用原 inode，额外正文复制为零；写回本轮修改的数据仍然需要 I/O。性能指标分三类：

- **checkpoint 操作时间**：guest PREPARE/DUMP/DETACH/INSTALL/FINISH 与宿主 begin/commit/运行时更新的串行阶段之和，排除实验通信等待。
- **暂停墙钟时间**：从 guest PREPARE 开始到解冻，包含串口输出和 9p 文件轮询。它反映此测试控制器的延迟，不能当作生产实现的最低延迟。
- **恢复后的成本**：第一次读文件重新建立映射、后续热读、事务收尾和按需生成子实例映射表，另行记录。

OverlayBD 原本就能原位封层。新增的 DAX 成本主要是将私有内容交接给共享映射、设备绑定与引用管理；现有事务与索引处理也占时间。为避免比较口径混淆，这里分别报告“优化前后的完整独立文件系统路径”和“相同修改页在 OverlayBD 存储后端的封层/restack”。后者不包含 VM 内存快照，不能推出完整 AgentENV checkpoint 的净增幅。

仍存在的主要成本是全文件映射撤销与之后的再次缺页、ext4 冻结/日志及 flush、持久索引可达节点重建和事务持久化。当前没有缩小映射撤销范围；`MAP_PRIVATE` 匿名数据仍按原协议保留。

## 本机实测怎样解读

32 MiB 设备、应用修改 64 页连续数据时，操作耗时中位数从 **651.8 ms 降到 107.6 ms（降低 83.5%）**。优化后的主要分项为：

- guest 冻结、撤销映射与写回：约 **36.4 ms**。
- 宿主持久存储适配器：约 **41.9 ms**，其中载入当前索引约 20.1 ms、保存新根约 8.8 ms。
- 新层绑定约 **4.68 ms**，guest 安装新映射约 **0.29 ms**，宿主更新运行时表约 **0.18 ms**。这三项合计约 **5.1 ms**，是当前映射管理的直接成本，不等于 DAX 相比完整 AgentENV 的全部净增量。
- 旧 writer 检查约 **5.2 ms**；其余事务、设备切换和持久化约 **18.5 ms**。各项中位数之和与总中位数有少量差异。

同一配置的 QMP 请求中位数从 **287 次降到 10 次**；checkpoint 写回量从约 **1.78 MiB 降到 288 KiB**。恢复后首次读 4 MiB 仍约 **7.8 ms**：本次保留全文件映射撤销，因此没有消除这项成本。

相同修改页在 OverlayBD 存储后端的同步、原位封层和 restack 合计约 **1 ms**。这说明我们当前约百毫秒的独立文件系统路径仍有明显成本，不能把正文零复制解读成 checkpoint 几乎免费；两者覆盖的操作不同，不能用约 106 ms 的差值冒充完整 VM checkpoint 的净 overhead。

## 映射元数据的内存开销

独立的 Python 分配测量中，64 页修改的运行时表更新峰值从 32 MiB 设备的 **约 2.59 MiB 降到 20.6 KiB**；128 MiB 设备从 **约 10.49 MiB 降到 20.5 KiB**。32 MiB 设备连续更新 20 轮后，优化后的保留对象约 360 KiB。见 [原始数据](results/mapping-memory.json)，用 `python3 performance/mapping_memory.py` 复现；这只是 Python 对象分配，不是整台 VM 的 RSS。

guest 不再分配原先的全盘 `next` 数组（32/128 MiB 设备分别需要 320 KiB/1.25 MiB）。代价是每视图新增 48 KiB 的绑定信息缓存，以及每个被覆盖逻辑页的 40 B extent 条目，另有 slab/XArray 开销。覆盖表随历史上修改过的不同页数增长，同一页再次修改会替换原条目；它不会随 checkpoint 次数无限叠加查找链。

## 复现

从 `incremental-dax` 开始，执行 `source env.sh`。需要已准备的 KVM、guest 根盘和内核环境。

```bash
python3 linux/idax/prepare.py
bash linux/qemu/build.sh
bash linux/env/build-kernel.sh basic
cargo build --release --features overlaybd --bin idax-control --bin checkpoint-storage-bench
python3 -m unittest discover -s performance -p 'test_*.py' -v
python3 performance/checkpoint_bench.py --mode after --mib 32 --pages 64 --rounds 3
```

完整成对矩阵使用 `python3 performance/run_matrix.py`，随后执行 `python3 performance/analyze.py`。矩阵按顺序运行，第二轮交换 before/after 顺序；不要同时运行其他 VM 压测或编译。每个配置两次独立 VM 启动，每台 VM 连续三个 checkpoint，保留全部六个样本，包括第一轮。

`before` 需要 `build/performance-baseline/` 中保存的优化前 `bzImage`、`qemu-system-x86_64`、`idax-control-release` 和 `linux/qemu/*.py`。本次在修改前保存了这些文件；来源版本与环境见 `results/environment.json`。这些二进制及运行磁盘不进入 Git。旧版源代码的恢复说明与差异另见 `baseline.md`。

脚本分工：

| 文件 | 用途 |
| --- | --- |
| `checkpoint_bench.py` / `guest.py` | 真实 ext4/KVM 工作负载、checkpoint 分阶段计时与字节验证 |
| `run_matrix.py` | 不同容量、修改量、分布的成对重复实验 |
| `storage_bench.rs` | 重放相同修改页到 OverlayBD，检查 restack 后字节一致 |
| `analyze.py` | 从原始样本生成测量报告 |
| `test_runtime.py` | 随机覆盖 oracle、授权区间、批量发布与重试检查 |

工作盘和完整镜像保存在忽略目录 `runtime/runs/perf-*`；可分享的计时、日志和摘要保存在 `performance/results/`。
