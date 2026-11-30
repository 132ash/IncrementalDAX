# Checkpoint、分支与完整 VM 恢复

## 1. 两类保存

文件系统 checkpoint 保存持久文件版本。完整 VM 快照还保存 RAM、CPU/设备状态和启动根盘，用于继续执行或派生 child。fanout 指从同一切点派生多个实例。

| 操作 | 恢复执行前的工作 | 父 VM 文件缓存 |
| --- | --- | --- |
| 普通 checkpoint | freeze/写回、原位封层、持久配置、变化清单、thaw | 保留普通 folio；回收后可按新清单共享 |
| fanout 保存 | 普通 checkpoint，加来源准备、驻留交接、RAM/device 和根盘保存 | 合格普通 folio 转为共享，已有共享范围保留 |
| child 恢复 | 来源绑定、RAM/device 加载、恢复登记、热范围 EPT 准备、cont/thaw | 继承切点文件状态，各 child 使用独立 upper |

普通 checkpoint 的来源解析与发布在冻结区间完成。运行期元数据准备提供独立实验开关，默认关闭；筛选与干扰结果见[checkpoint 时延优化](../improvement/20261129-checkpoint-latency/STEP.md)。

## 2. 原位封层与持久边界

```text
冻结 ext4，完成数据写回和 journal
  → 后端排空 I/O
  → 在当前 upper 尾部追加 native index/trailer
  → 原 data inode 转为只读，创建独立名称的新 upper
  → 同步封存 data/index、新 upper data/index 和两份 pending 配置
  → 同步目录，rename snapshot-N.json 与 image.json，再同步目录
  → 解析变化 inode，发布来源清单增量
  → 普通 checkpoint 解冻；fanout 继续缓存交接
```

sealed data 保留原文件名、inode 和 payload 偏移，封层复用原正文及内存中的 native index。持久发布包含文件同步、原子 rename 和目录同步。`snapshot-N.json` 描述封存层集合，`image.json` 另外指向下一代 upper。

关闭旧 upper 的可写句柄后，封存来源满足只读文件 THP 的条件。新 upper 使用随机 UUID 命名。正常 fsync 同步原生 data/index；层结构改变时发布配置。

控制入口为 native 服务的 `{"operation":"checkpoint"}`。调用方冻结 ext4，后端独占屏障完成封层与持久配置，控制器完成清单更新后解冻。fanout 将同一冻结区间保留至 RAM/device 保存。分别记录 freeze、seal、index、publish、handoff 和完整暂停；`files_sync_ns` 是 publish 内部的文件同步耗时。

## 3. 中断后恢复

镜像所有权锁保证只有一个服务修改当前配置。重开时检查配置中的 upper：

1. **封层 trailer 完整。** 将原路径纳入 lower，建立下一代 upper，完成配置发布。
2. **trailer 尚未完成。** 恢复需要的写权限，按 writable index 的最高有效 payload 位置裁去未提交尾部，继续打开原 upper。
3. **新配置已发布。** 打开新层集合及新 upper。

持久文件状态由 native index 与配置决定。共享清单描述映射方式，可根据封存版本重建。清单与控制器增量的保存格式见[来源清单](SOURCE-CATALOG.md)。

后端封层结果未知时，控制器保持 VM 暂停。其余 fanout 失败路径取消在途迁移，恢复父 VM 并释放临时 FD；已确认切点通过独立恢复验证。测试覆盖十个后端提交边界和九个 VM 控制边界。

## 4. fanout 时的缓存交接

fanout 依次卸载 host 导出、冻结文件系统、封层、发布清单、交接驻留页和记录热范围。整个流程使用同一磁盘切点。活跃身份在该冻结区间内复用，结束后释放。

控制器从已访问文件中选出仍驻留、可共享的普通 folio，解析其当前封存来源。来源预读/EPT 预建与 guest 缓存交接并行，汇合后再保存可恢复状态。

guest 在布局和映射锁保护下，按 64 页批次写保护旧 PTE，完成 TLB 同步，再检查 dirty/writeback、DMA pin、mlock 和额外引用。可转换的 clean order-0 folio 退出普通缓存，索引与已有文件 PTE 改指只读来源；固定页保留普通 folio。已共享条目保持原引用。

安装前创建的普通 VMA 转换为可容纳设备页的 `VM_MIXEDMAP`。锁页映射继续使用普通页，`MAP_PRIVATE` 已形成的匿名副本保留。准备、缓存替换和 PTE 更新时间分开记录，完整暂停采用墙钟。

交接使合格文件页退出 guest RAM 快照。保存前通过 `page_reporting.checkpoint_flush` 同步推进空闲页报告，保持 order=9、最多 16 轮，耗时计入保存。稳态内存观察在计时结束后等待 3 秒。

## 5. 完整 VM 保存与恢复

快照保存 RAM/device、root qcow2、文件系统配置、来源绑定坐标及热范围。QEMU 开启 `incremental-dax.external-sources=on`；VMState 记录 PCI/设备寄存器、来源身份、binding/generation、guest 地址坐标和引用计数。正文由封存文件提供。

RAM 迁移通过 `getfd` 直接传入文件 FD。保存期间每 5 ms 最多提交一个完整的 64 MiB 区间做异步写回，迁移结束后回收写回线程并执行最终 fsync。RAM 元数据、控制器清单与根盘副本完成各自同步后，保存返回完成。

```text
打开并核对只读来源 → 批量绑定原坐标
  → 加载 RAM/device 和 guest 页表，保持暂停
  → post_load 核对来源，恢复引用与实际登记范围
  → 登记 KVM 来源，准备热范围 EPT → cont / thaw
```

完整 VM 恢复目前核对本机来源 `(device, inode)` 和只读属性，缺失或替换来源会使恢复失败。预生成清单可根据层 UUID 关联复制后的来源；完整 VM 跨宿主恢复仍需实现和验证。

热范围按 binding/generation 合并，恢复预建可合并最多 64 KiB 的间隔，额外覆盖字节另记。child 继承 guest PTE 和设备描述，新 VM 的宿主 EPT 重新建立。自适应策略更新 epoch，重新确认宿主策略。

`x-idax-prefault-data` 使用封存 memfd 传递有界二进制范围，每批最多 32768 条。接收端核对封存状态、长度、数量、对齐、binding 代次及范围权限后，执行同一预建逻辑。QMP 连接串行匹配请求编号；正常及失败路径均关闭传入 FD。

各 child 使用独立 upper。测试比较同来源偏移的宿主 PFN，核对父子独立写入、别名读回、fsync 重开及旧切点恢复。

## 6. 资源回收与历史版本

设备描述按 2 MiB 小节登记，连续注册组最多 64 MiB。当前预登记训练范围，其余实际访问时登记。来源条目、PTE/GUP 和在途请求释放后，描述进入有序退休队列；控制器在 checkpoint 后解绑零引用来源。

成功冻结发布后，若全部 binding 的编号/代次仍存在于非空清单 section，清单持有的设备引用可证明本轮没有零引用 binding，控制器省去一次退休查询。缺少任一对应关系时执行设备查询和正常退休。功能验证逐次核对设备引用。

来源缓存回收合并活跃 VM 的保留范围，对未被映射使用的完整 2 MiB 窗口定向释放，核对实际驻留变化。最终配置在整段工具后的准备窗口回收；运行中周期扫描的 CPU 成本较高。

32 代实验每代覆盖写 4 MiB，并执行普通文件增长/截短、删除重建和训练小文件写入；第 8/16/24/32 代各恢复三个 child，最后重放第 24/32 代。最终活跃 binding 为 2、零引用为 0、设备描述 4.6875 MiB，退出后为 0。保留 33 个持久层、60 个 backend FD、4 个 QEMU 来源 FD；清单增量为 5 条、440 字节。

## 7. 准备时间

完整 ready 从 checkpoint 开始，到父 VM 与所有 child 均 thaw、可执行后缀为止。保存、并行恢复和来源预建可能重叠，因此直接测墙钟，各阶段另外列出。

逐工具轮的普通 checkpoint 累计、最终保存、完整 ready、工具回归和资源结果见[本轮结果](../improvement/20261129-checkpoint-latency/RESULTS.md)。

源码：[native_snapshot.rs](../../baselines/AgentENV/storage/overlaybd/src/image/native_snapshot.rs)、[native_catalog.py](../linux/qemu/native_catalog.py)、[native_memory.py](../linux/qemu/native_memory.py)、[demand_branch.py](../performance/scripts/demand_branch.py)。
