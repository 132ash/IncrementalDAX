# 页级诊断公共组件

[guest 探针](probe.c) 和 [stream](stream.py) 定义页事件与格式。[state](state.py) 处理页的生命周期，[sources](sources.py) 解析封存层的来源。跨代以文件标识、代次和逻辑偏移对齐。原始 GPA、扇区、页内容只保留在私有目录。

[宿主 KVM 追踪](kvm_trace.py)由标准 KVM 阶段的[诊断入口](../../../improvements/standard-kvm/scripts/run.py)调用。它只记录本次命令及子进程的两类 ioctl 调用计数，并在结束时清理私有 tracefs 实例。

现行短图的冻结与块提交探针见 [next_io.c](../../setup/next_io.c)，按页核验见 [checkpoint](../README.md)。两种探针的分母、时间窗口和版本不同。

[私有事件流](../ownership.py)在每条分支核验恢复的冻结标记及生产者游标。[records](records.py)核验事件摘要和命令区间，[writeback](writeback.py)按实际写入、分配、提交、重新排队及完成还原页版本。W 的原页筛选与 C 的[生命周期诊断](../lifecycle.py)共用这套解码。Ruff C 采用 524,288 条记录的环，其他路径保留 262,144 条。环绕覆盖或标记不符即中止，禁止跳过缺失部分。

[普通文件诊断](../files/README.md)使用独立大环模块 `file_rq.ko`。仅该模块定义 `IDAX_FILE_RQ`。写请求发出、完成、重排分别为 `Q/K/J`，读为 `q/k/j`，独立 FLUSH 为 `!/=/?`。请求行的 inode 和 generation 字段分别保存 FUA 和 PREFLUSH 标志。按[请求核账](../files/account.py)区分失败、零长完成、重排和正文，禁止按文件身份解析这些行。

[整图写入诊断](../writers.py)使用独立的 `writers.ko` 或 `branches.ko` 和大环。两种模块在每条成功的 `W` 前记录一条 `@`。两条记录在同一把锁下写入，一次发布游标。`@` 的布局为小端 `<16sI8sI`，依次是线程组主线程名、TGID、写入时文件名末尾至多八个字节和事件标记。取名时锁繁忙就留空。名称不证明文件身份、编译目标或完整路径。每个独立根分别安装自己的环，恢复时核对父根的页表位置、游标与冻结标记。

[解码器](writers.py)检查写入上下文与命令边界，沿用写回验证器的文件代次和失效规则。评分后在原剪枝终验期间异步读取已核验 VMM 的 RAM pagemap，交替采两轮。只有两轮都在保存前完成且宿主页框不变时才接受。无预热、驱逐或额外同步。原始事件、名称片段和页框信息都只能存于私有批次。[复算说明](../../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)

[`branches.ko`](branches.h) 不采集页表。在已有页锁内，分别于 `idax_cache_write_end` 入口和 `ext4_bio_write_folio` 入口计算有效前缀 SHA-256。前者仅在返回值等于复制长度时保留摘要。每条 `w` 或 `b` 前原子发布两行，标记为 `[` 和 `]`。首行前 28 字节和次行的 `extra` 拼接为摘要。次行的 `offset/length/inode` 依次是预期文件长度、摘要有效长度和当时链接数。有效长度为零表示无法采样。[解码](branches.py)按绝对游标读取，重写清除旧确认，长度相同时两份有效摘要须一致。仍需独立核对成功写、请求完成、未初始化区间转换和文件失效。详见[多图复算](../../../improvements/standard-kvm/results/EVIDENCE.md#分叉与历史检索)。
