# 转换诊断口径

正式计时关闭逐调用探针。独立诊断通过 `benchmarks/experiments/write_matrix.py` 的 `--mechanism`、`--profile` 或 `--allocations` 采集，当前结果见[证据目录](../../performance/evidence/README.md)。

## 操作计数

`--mechanism` 使用 kprobe 观察函数调用，通过 perf 事件统计应用线程的分配及 TLB 刷新。kprobe 是内核函数入口的动态观察点；`IDAX_TRANSITION_STATS` 同时记录准备、消费和转换次数。

P20 的 65,536 次准备后 4 KiB 写中，待用消费、登记直接激活和索引转换均为 65,536；按需取页、旧内容复制、索引删除／建立和通用登记查询均为零。

快路径直接调用 `down_write(&u->lock)`，`idax_upper_lock` 探针只计入通用入口。临界区与锁顺序通过代码检查，提交次数由 `commit_calls` 和转换计数核对。

4 KiB 逐调用完成页表提交。64 KiB 诊断的 4,096 次写跨两个文件物理范围，形成 4,097 批，TLB 总事件为 4,313；该总数还包含地址空间切换。通用批次使用锁外输入暂存，记录两次小对象分配和一次物理页分配／批次。

## 分配与 CPU

`--allocations` 记录分配事件及栈。P20 4 KiB 原始 trace 有 442 条事件与栈记录，对应 221 次分配：178 次来自 ext4 时间戳日志，43 次来自诊断设置及关闭，IDAX 转换分配为零。slab 是内核复用小对象的分配器。

`--profile` 使用应用线程 CPU 时钟采样，guest kallsyms 将地址解析为函数。74 个栈样本中，填充与发布占 29 个，PTE 维护占 24 个，系统调用及辅助路径占 21 个；TLB 刷新为叶函数的样本有 15 个。63 个不同地址解析了 62 个，丢失和溢出计数均为零。

`experiments/diagnose.py` 汇总调用、分配和栈分类。全部诊断在 checkpoint 开始前结束，原始计时与诊断分目录保存。
