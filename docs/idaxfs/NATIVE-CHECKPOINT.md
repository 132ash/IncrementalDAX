# Checkpoint、分支与完整 VM 恢复

文件系统 checkpoint 持久保存磁盘版本；完整 VM 快照同时保存 RAM、CPU/设备、启动根盘和来源元数据。父沙箱可继续执行，child 从保存切点恢复并使用独立 upper。

## 保存顺序

```mermaid
flowchart TD
    A[卸载 host 导出] --> B[冻结 ext4 / 写回 / journal]
    B --> C[后端排空 I/O、原位封层、持久发布新根]
    C --> D[更新 guest 来源根与变化状态]
    D --> E{保存类型}
    E -->|普通 checkpoint| F[保留普通热页、thaw]
    E -->|完整分支快照| G[驻留页共享交接与热映射准备]
    G --> H[空闲页报告、保存 RAM / CPU / 设备]
    H --> I[持久保存根盘、来源及控制元数据]
    I --> J[父沙箱 cont / thaw]
    I --> K[child 绑定来源、加载状态、准备 EPT、thaw]
```

普通 checkpoint 保留父 VM 的普通 folio，后续回收再读时可使用新封存来源。完整分支保存交接合格驻留页，使这些正文退出 guest RAM 快照，随后由父子共享。

## 封层与持久发布

冻结 ext4 后，native 后端通过独占 I/O 屏障排空此前请求，在当前 data 尾部写入 native index/trailer，并将原 data 转为只读来源。正文保持原 inode 和 payload 偏移，新 upper 使用独立文件。

共享块索引只复制变化路径。封存 data/index、新 upper、索引节点与根描述完成文件同步后，配置通过 pending 文件和 rename 发布，再同步目录。`snapshot-N.json` 描述保存切点，`image.json` 同时指向继续运行的新 upper。普通 FLUSH/FUA 同步 data/index，层结构变化触发配置发布。

镜像所有权锁串行化配置修改。重开时，完整 trailer 对应已封存版本；未完成 trailer 按有效 writable index 裁去未提交尾部；已发布配置直接打开新层集合。后端提交边界测试覆盖 10 个中断位置，并验证父 VM 继续执行及保留切点恢复。

## 驻留页交接

控制器通过内核当前集合取得合格普通驻留页及来源范围。来源预读/EPT 准备可与 guest 交接并行，全部完成后再保存 VM 状态。

guest 按最多 64 页批次写保护旧 PTE并同步 TLB，检查 dirty/writeback、DMA pin、mlock 和额外引用。可转换的 clean order-0 folio 退出普通缓存，文件缓存条目与已有文件 PTE 改指只读来源；固定页继续使用普通 folio。已有共享范围及 `MAP_PRIVATE` 匿名副本保留。

保存前同步推进空闲页报告，使用 order=9、最多 16 轮，使释放出的 guest RAM 可从宿主回收。该工作计入完整保存。RAM 迁移流通过 FD 传入 QEMU；后台按完整区间推进写回，结束时等待并最终 fsync，随后同步元数据及根盘副本。

## restore ready

恢复从创建子沙箱后端开始计时，包含以下工作：

1. 从切点创建独立 upper，准备根盘及 QEMU。
2. 打开并核对只读来源，恢复原 binding、generation 和设备地址。
3. 加载 RAM、CPU/设备状态和 guest 页表，保持暂停。
4. 注册来源，恢复设备窗口与提示，按热范围准备 EPT。
5. `cont`、恢复控制连接并 `thaw`，返回 ready。

恢复提示保存来源、代次和覆盖范围；当前提示预映射上限为 2 MiB。热范围可按来源合并，并用封存 memfd 传入有界二进制批次；接收端核对长度、对齐、代次与权限。

普通 RAM 经迁移流恢复到各 child 的独立内存。IDAX 外部共享文件正文继续由封存文件提供。完整 VM 恢复核对本机来源 `(device, inode)` 与只读属性，因此当前快照恢复要求来源身份保持有效；跨宿主迁移需要来源身份重绑定。

## 三种计时边界

| 指标 | 起止与内容 |
| --- | --- |
| 保存前处理，`checkpoint_ns` | freeze/写回、后端持久封层、来源更新；IDAX 另含驻留文件页交接与映射准备 |
| 完整快照保存，`save_ns` | 从卸载 host 导出开始，到 RAM/device、根盘与元数据持久保存完成；包括保存前处理，结束点在父沙箱 cont/thaw 前 |
| restore ready | 从开始创建子沙箱后端，到加载状态、来源关联和 thaw 完成 |

`pause_ns` 另外保留到父 VM 恢复执行的暂停时间。累计保存时间按实际切点求和；一个切点可以恢复多个 child。并发恢复的单 child 时间、整组墙钟和所有恢复组区间并集分别报告。

**七条 Xarray／BPO** 的两次保存累计值如下；两侧各测两次并取中位数。

| 分项 | IDAX ms | OverlayBD ms |
| --- | ---: | ---: |
| 冻结与写回 | 14.2 | 12.4 |
| 后端封层与持久发布 | 9.6 | 14.1 |
| 驻留文件页交接与映射准备 | 110.1 | 0.0 |
| 来源更新、回收及其他控制 | 14.2 | 0.1 |
| 保存前处理合计 | 148.1 | 26.5 |
| 完整快照保存 | 832.8 | 835.8 |
| 单 child 平均 restore | 388.3 | 530.5 |

几十 ms 的 OverlayBD 数值和一百多 ms 的 IDAX 数值都对应保存前处理，IDAX 在该区间完成额外共享准备。完整保存约为 0.83 s，已包含 RAM/device 和持久同步。[逐切点数据](../../idaxfs/performance/data/README.md)、[逐 child 数据](../../idaxfs/performance/data/README.md)保留分项。

此前按工具轮执行 3 或 7 次普通 checkpoint 的实验还将 thaw 计入结束点；其累计值随切点数量和边界变化。最新比较统一使用真实策略分叉点，具体调度见[任务与策略](../../idaxfs/performance/WORKLOADS.md)。

## 回收与失败处理

控制器保护当前磁盘根、guest 读取根和保留切点，并通过共享 FD 锁保护来源。映射引用退出后，设备释放描述与窗口；磁盘 GC 每轮检查有界数量的候选文件。保留切点释放后，其独占资源才可回收。

后端封层结果未知时，控制器保持 VM 暂停并等待恢复判定。VM 保存失败时取消在途迁移、释放临时 FD；已知可恢复状态继续执行解冻与清理。来源、分支隔离、持久发布和中断检查见[验证](TESTING.md)。

源码：[native_snapshot.rs](../../idaxfs/dependencies/agentenv.patch)、[native_memory.py](../../idaxfs/linux/qemu/native_memory.py)、[native_catalog.py](../../idaxfs/linux/qemu/native_catalog.py)、[rl_rollout.py](../../idaxfs/performance/scripts/rl_rollout.py)。
